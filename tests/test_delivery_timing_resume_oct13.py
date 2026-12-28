from web.delivery_timing import new_timing, summarize_delivery, permission_binding
from web.delivery_timing import observe_download_permission as _observe_download_permission
from tests.test_segment_delivery_oct09 import setup, run_final
import pytest

def synthetic_binding(value):
    return {**permission_binding(value), 'output_files': [{'artifact': 'final.zh.burned.mp4',
            'path': 'synthetic/full.mp4', 'file_signature': [10,20,30]}]}

def observe_download_permission(value, artifact, observed_at):
    return _observe_download_permission(value, artifact, observed_at, current_binding=synthetic_binding(value))

def receipt_job():
    return {"generation": 1, "delivery_timing": new_timing("2026-10-13T08:00:00+08:00"),
            "options": {"segment_pipeline": True}, "video_parts_current": True,
            "artifacts": {"final.part01.mp4": "one", "final.part02.mp4": "two"},
            "exports": {"burned_video": {"status": "completed", "input_fingerprint": "current",
                                        "completed_at": "2026-10-13T08:20:00+08:00"},
                        "video_parts": {"status": "completed", "parts": [
                            {"artifact": "final.part01.mp4", "file_signature": [1,2,3]},
                            {"artifact": "final.part02.mp4", "file_signature": [4,5,6]}]}}}

def metric(value):
    return summarize_delivery(value, video_current=True, review_ready=True,
                              observed_at="2026-10-13T09:00:00+08:00", current_binding=synthetic_binding(value))

def test_late_download_gate_is_not_retroactively_measured_at_encode_finish():
    value = {"generation": 1, "delivery_timing": new_timing("2026-10-13T08:00:00+08:00"),
             "options": {}, "exports": {"burned_video": {"status": "completed",
             "input_fingerprint": "current", "completed_at": "2026-10-13T08:20:00+08:00"}}}
    blocked = summarize_delivery(value, video_current=False, review_ready=True,
                                 observed_at="2026-10-13T08:25:00+08:00")
    assert blocked["end_to_end_seconds"] is None
    allowed = summarize_delivery(value, video_current=True, review_ready=True,
                                 observed_at="2026-10-13T08:30:00+08:00")
    # No first successful download permission event exists. Encode finish alone
    # cannot certify a downloadable end-to-end endpoint ten minutes earlier.
    assert allowed["end_to_end_seconds"] is None

def test_all_parts_and_full_permission_required_then_first_observation_frozen():
    value = receipt_job()
    for name in ['final.zh.burned.mp4', 'final.part01.mp4']:
        assert observe_download_permission(value, name, "2026-10-13T08:30:00+08:00")
    assert metric(value)['end_to_end_seconds'] is None
    assert observe_download_permission(value, 'final.part02.mp4', "2026-10-13T08:35:00+08:00")
    assert metric(value)['end_to_end_seconds'] == 2100
    assert not observe_download_permission(value, 'final.part02.mp4', "2026-10-13T08:40:00+08:00")
    assert metric(value)['end_to_end_seconds'] == 2100

@pytest.mark.parametrize('change', ['generation', 'fingerprint', 'part_signature', 'export_completed'])
def test_changed_binding_cannot_reuse_or_overwrite_prior_permission(change):
    value = receipt_job()
    for name in ['final.zh.burned.mp4', 'final.part01.mp4', 'final.part02.mp4']:
        observe_download_permission(value, name, "2026-10-13T08:30:00+08:00")
    import copy
    prior = copy.deepcopy(value['delivery_timing']['permission_observations'][0])
    if change == 'generation': value['generation'] += 1
    if change == 'fingerprint': value['exports']['burned_video']['input_fingerprint'] = 'changed'
    if change == 'part_signature': value['exports']['video_parts']['parts'][0]['file_signature'] = [7,8,9]
    if change == 'export_completed': value['exports']['burned_video']['completed_at'] = "2026-10-13T08:31:00+08:00"
    assert metric(value)['end_to_end_seconds'] is None
    observe_download_permission(value, 'final.zh.burned.mp4', "2026-10-13T08:35:00+08:00")
    assert value['delivery_timing']['permission_observations'][0] == prior

def test_real_permission_entrypoint_freezes_only_after_full_and_part_pass(setup):
    manager, workspace, video, subtitle, calls = setup
    value = manager._load('segment-case')
    value['delivery_timing'] = new_timing(value['created_at'])
    manager._save(value)
    run_final(manager, video, subtitle)  # All media functions in setup are offline stubs.
    assert manager.get('segment-case')['delivery_metrics']['end_to_end_seconds'] is None
    manager.artifact_path('segment-case', 'final.zh.burned.mp4')
    assert manager.get('segment-case')['delivery_metrics']['end_to_end_seconds'] is None
    manager.artifact_path('segment-case', 'final.part01.mp4')
    assert manager.get('segment-case')['delivery_metrics']['end_to_end_seconds'] is not None

def test_failed_part_path_never_freezes_permission(setup):
    manager, workspace, video, subtitle, calls = setup
    value = manager._load('segment-case'); value['delivery_timing'] = new_timing(value['created_at']); manager._save(value)
    run_final(manager, video, subtitle)
    manager.artifact_path('segment-case', 'final.zh.burned.mp4')
    value = manager._load('segment-case')
    part = manager._safe_job_path('segment-case', value['artifacts']['final.part01.mp4'])
    part.write_bytes(b'changed synthetic file')
    with pytest.raises(FileNotFoundError): manager.artifact_path('segment-case', 'final.part01.mp4')
    assert manager.get('segment-case')['delivery_metrics']['end_to_end_seconds'] is None

def test_replaced_full_output_requires_new_actual_file_permission_receipt(setup):
    manager, workspace, video, subtitle, calls = setup
    value = manager._load('segment-case'); value['delivery_timing'] = new_timing(value['created_at']); manager._save(value)
    run_final(manager, video, subtitle)
    manager.artifact_path('segment-case', 'final.zh.burned.mp4')
    manager.artifact_path('segment-case', 'final.part01.mp4')
    import copy
    prior = copy.deepcopy(manager._load('segment-case')['delivery_timing']['permission_observations'])
    full = manager.artifact_path('segment-case', 'final.zh.burned.mp4')
    full.write_bytes(full.read_bytes() + b'replaced synthetic output')
    assert manager.get('segment-case')['burned_video_current']  # Existing content-input gate remains true.
    assert manager.get('segment-case')['delivery_metrics']['end_to_end_seconds'] is None
    manager.artifact_path('segment-case', 'final.zh.burned.mp4')
    assert manager.get('segment-case')['delivery_metrics']['end_to_end_seconds'] is None
    manager.artifact_path('segment-case', 'final.part01.mp4')
    current = manager._load('segment-case')['delivery_timing']['permission_observations']
    assert current[:len(prior)] == prior
    assert len(current) == len(prior) + 1

def test_old_permission_without_actual_output_signature_is_unknown_and_preserved():
    value = receipt_job()
    old = {'binding': permission_binding(value), 'all_downloads_observed_at': '2026-10-13T08:30:00+08:00'}
    value['delivery_timing']['permission_observations'] = [old]
    assert metric(value)['end_to_end_seconds'] is None
    assert not _observe_download_permission(value, 'final.zh.burned.mp4', '2026-10-13T08:40:00+08:00')
    assert value['delivery_timing']['permission_observations'] == [old]

def test_output_replacement_during_final_permission_recheck_is_not_recorded(setup, monkeypatch):
    manager, workspace, video, subtitle, calls = setup
    value = manager._load('segment-case'); value['delivery_timing'] = new_timing(value['created_at']); manager._save(value)
    run_final(manager, video, subtitle)
    original = manager._with_summary
    count = [0]
    def replace_after_recheck(job, **kwargs):
        result = original(job, **kwargs)
        count[0] += 1
        if count[0] == 2:  # Initial get, then the final in-lock review gate.
            output = manager._safe_job_path('segment-case', job['artifacts']['final.zh.burned.mp4'])
            output.write_bytes(output.read_bytes() + b'concurrent synthetic replacement')
        return result
    monkeypatch.setattr(manager, '_with_summary', replace_after_recheck)
    with pytest.raises(FileNotFoundError):
        manager.artifact_path('segment-case', 'final.zh.burned.mp4')
    assert 'permission_observations' not in manager._load('segment-case')['delivery_timing']
