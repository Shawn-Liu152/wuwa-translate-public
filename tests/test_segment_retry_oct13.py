"""Offline regressions for wasted work during duplicate callbacks and retries."""
from concurrent.futures import Future
import hashlib

from tests.test_segment_delivery_oct09 import setup, run_final


def candidate_payload(workspace, source):
    risk = workspace/'candidate-risk.json'
    review = workspace/'candidate-review.json'
    risk.write_text('{"items":[]}', encoding='utf-8')
    review.write_text('{"items":[]}', encoding='utf-8')
    return {'candidate_only': True, 'index': 0, 'start_seconds': 0,
            'end_seconds': 300, 'review_required': False,
            'final_srt_path': str(source), 'risks_path': str(risk),
            'round2_results_path': str(review),
            'subtitle_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
            'risks_sha256': hashlib.sha256(risk.read_bytes()).hexdigest(),
            'review_sha256': hashlib.sha256(review.read_bytes()).hexdigest()}


def test_duplicate_notification_preserves_active_encode_input(setup, monkeypatch):
    manager, workspace, video, subtitle, calls = setup
    job = manager._load('segment-case')
    job['options']['burn_after_translation'] = True
    manager._save(job)
    submitted = []
    future = Future()
    def enqueue(*args):
        submitted.append(args)
        return future
    monkeypatch.setattr(manager.burn_pool, 'submit', enqueue)
    try:
        manager._early_segment_ready('segment-case', 2, candidate_payload(workspace, subtitle))
        first_payload = submitted[0][-1]
        from pathlib import Path
        candidate = Path(first_payload['candidate_path'])
        original = candidate.read_bytes()
        manager._set_segment_state('segment-case', 2, 1, 'running', progress=54)
        replacement = workspace/'new-candidate.srt'
        replacement.write_text(subtitle.read_text(encoding='utf-8').replace('你好', '您好'), encoding='utf-8')
        manager._early_segment_ready('segment-case', 2, candidate_payload(workspace, replacement))
        assert candidate.read_bytes() == original
        entry = manager._load('segment-case')['exports']['processing_segments']['items'][0]
        assert (entry['status'], entry['progress']) == ('running', 54)
        assert len(submitted) == 1
    finally:
        future.cancel()
