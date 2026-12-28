"""Regression tests for q63 optimizations: concurrency, keep-alive, media-clip preview, hardlink, and semantic review."""
from __future__ import annotations

import contextlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx

from pipeline.config import Config
from pipeline import provider_coordinator
from pipeline.translate.llm import OpenAICompatibleTranslator


def test_default_provider_concurrency_unlocks_up_to_8_slots():
    provider_coordinator._REGISTRY.clear()
    try:
        assert Config.LLM_PROVIDER_CONCURRENCY == 8
        translator = OpenAICompatibleTranslator(
            api_key="local-test",
            model="q63-concurrency-model",
            base_url="http://127.0.0.1:9/v1",
            disable_thinking="off",
        )
        try:
            assert translator._provider_coordinator.limits.concurrency == 8
            barrier = threading.Barrier(6, timeout=3.0)
            active = 0
            peak = 0
            lock = threading.Lock()

            def worker():
                nonlocal active, peak
                lease = translator._provider_coordinator.acquire()
                try:
                    with lock:
                        active += 1
                        peak = max(peak, active)
                    barrier.wait()
                finally:
                    with lock:
                        active -= 1
                    lease.finish("success")

            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(worker) for _ in range(6)]
                for f in futs:
                    f.result(timeout=5.0)
            assert peak == 6
        finally:
            translator.close()
    finally:
        provider_coordinator._REGISTRY.clear()


def test_llm_http_client_uses_bounded_keepalive_pool(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.closed = False

        def stream(self, *args, **kwargs):
            return contextlib.nullcontext(SimpleNamespace(
                status_code=200,
                iter_lines=lambda: iter(['data: {"choices":[{"delta":{"content":"OK"}}]}', "data: [DONE]"]),
                close=lambda: None,
            ))

        def close(self):
            self.closed = True

    fake_httpx = SimpleNamespace(
        Client=FakeClient,
        Limits=httpx.Limits,
        Timeout=httpx.Timeout,
        ConnectError=httpx.ConnectError,
        TimeoutException=httpx.TimeoutException,
    )
    translator = OpenAICompatibleTranslator(
        api_key="local-test",
        model="q63-keepalive-model",
        base_url="http://127.0.0.1:9/v1",
        disable_thinking="off",
    )
    try:
        with translator._post(fake_httpx, "http://127.0.0.1:9/v1/chat/completions", {}, {}, stream=True):
            pass
        limits = captured.get("limits")
        assert isinstance(limits, httpx.Limits)
        assert limits.max_connections == 16
        assert limits.max_keepalive_connections == 8
        assert limits.keepalive_expiry == 15.0
        client = translator._http_client
        assert client is not None and not client.closed
        translator.close()
        assert client.closed
    finally:
        translator.close()


def _make_auth_client(tmp_path, monkeypatch):
    import secrets
    from fastapi.testclient import TestClient
    from web import app as app_module
    from web import jobs as jobs_module
    from web.private_cookie_store import PrivateCookieStore

    jobs_root = tmp_path / "jobs"
    jobs_root.mkdir()
    monkeypatch.setattr(jobs_module, "JOBS_ROOT", jobs_root)
    mgr = jobs_module.JobManager(
        PrivateCookieStore(
            tmp_path / "private-cookies",
            legacy_jobs_root=jobs_root,
            enforce_os_acl=False,
        )
    )
    monkeypatch.setattr(mgr, "_submit", lambda *args, **kwargs: None)
    monkeypatch.setattr(app_module, "manager", mgr)
    app_module._media_clip_cache.clear()
    bootstrap = secrets.token_urlsafe(24)
    app_module.configure_local_access(
        session_token=secrets.token_urlsafe(24),
        bootstrap_token=bootstrap,
        csrf_token=secrets.token_urlsafe(24),
        launch_challenge=secrets.token_urlsafe(24),
    )
    client = TestClient(app_module.app)
    boot = client.post(
        "/api/session/bootstrap",
        headers={"origin": "http://testserver", "X-Subtitle-Bootstrap": bootstrap},
    )
    assert boot.status_code == 200
    proof = boot.json()["proof_token"]
    csrf = boot.json()["csrf_token"]
    return app_module, mgr, jobs_root, client, {"X-Subtitle-Proof": proof, "X-Subtitle-CSRF": csrf}


def _upload_demo_job(client, headers):
    srt = b"1\n00:00:00,000 --> 00:00:02,000\nHello world from the demo video.\n"
    r = client.post(
        "/api/jobs",
        headers=headers,
        files={
            "capcut_en": ("capcut.srt", srt, "application/x-subrip"),
            "whisper_en": ("whisper.srt", srt, "application/x-subrip"),
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_media_clip_requires_auth_validates_bounds_and_allows_csp(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    app_module, mgr, _root, client, headers = _make_auth_client(tmp_path, monkeypatch)
    try:
        home = client.get("/")
        assert "media-src 'self' blob:" in home.headers["content-security-policy"]

        # Unauthenticated request (no proof / no session) must return 401
        unauth = TestClient(app_module.app)
        try:
            r = unauth.get("/api/jobs/missing/media-clip?start_ms=0&end_ms=2000")
            assert r.status_code == 401
        finally:
            unauth.close()
        # Missing X-Subtitle-Proof even with valid session cookie must return 401
        assert client.get("/api/jobs/missing/media-clip?start_ms=0&end_ms=2000").status_code == 401

        job = _upload_demo_job(client, headers)
        job_id = job["id"]

        # Invalid ranges -> 422
        assert client.get(f"/api/jobs/{job_id}/media-clip?start_ms=2000&end_ms=2000", headers=headers).status_code == 422
        assert client.get(f"/api/jobs/{job_id}/media-clip?start_ms=3000&end_ms=1000", headers=headers).status_code == 422
        assert client.get(f"/api/jobs/{job_id}/media-clip?start_ms=0&end_ms=35000", headers=headers).status_code == 422

        # Valid range on job without video -> 404
        assert client.get(f"/api/jobs/{job_id}/media-clip?start_ms=0&end_ms=2000", headers=headers).status_code == 404
    finally:
        client.close()
        mgr.close()


def test_media_clip_extracts_valid_mp4_caches_in_memory_and_writes_zero_files(tmp_path, monkeypatch):
    import shutil
    import subprocess
    import pytest

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not available")

    app_module, mgr, jobs_root, client, headers = _make_auth_client(tmp_path, monkeypatch)
    try:
        job = _upload_demo_job(client, headers)
        job_id = job["id"]
        ws = jobs_root / job_id
        video_path = ws / "source.mp4"
        subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=3:size=640x360:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", str(video_path),
            ],
            check=True,
            timeout=20,
        )
        stored = mgr._load(job_id)
        stored.setdefault("artifacts", {})["video"] = str(video_path)
        mgr._save(stored)

        before_files = sorted(p.name for p in ws.iterdir())
        resp1 = client.get(f"/api/jobs/{job_id}/media-clip?start_ms=500&end_ms=2000", headers=headers)
        assert resp1.status_code == 200
        assert resp1.headers["content-type"].startswith("video/mp4")
        assert resp1.headers["cache-control"] == "no-store"
        assert len(resp1.content) > 1024
        assert b"ftyp" in resp1.content[:64]
        assert b"moov" in resp1.content[:4096]
        after_files = sorted(p.name for p in ws.iterdir())
        assert after_files == before_files, "media-clip must not write any files into the job workspace"

        # Second request for identical range must hit in-memory LRU cache without invoking FFmpeg
        monkeypatch.setattr(
            app_module,
            "_extract_media_clip_bytes",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should hit LRU cache")),
        )
        resp2 = client.get(f"/api/jobs/{job_id}/media-clip?start_ms=500&end_ms=2000", headers=headers)
        assert resp2.status_code == 200
        assert resp2.content == resp1.content
    finally:
        client.close()
        mgr.close()


def test_split_by_size_single_part_uses_hardlink_and_falls_back(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess
    import pytest
    from pipeline import media_segments

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not (ffmpeg and ffprobe):
        pytest.skip("ffmpeg/ffprobe not available")

    src = tmp_path / "full.mp4"
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-movflags", "+faststart", "-shortest", str(src),
        ],
        check=True,
        timeout=20,
    )
    src_bytes = src.read_bytes()

    dest1 = tmp_path / "parts_link"
    res1 = media_segments.split_by_size(
        src, dest1, max_bytes=16_000_000_000, ffmpeg_path=ffmpeg, ffprobe_path=ffprobe,
    )
    part1 = dest1 / "part001.mp4"
    assert part1.is_file() and not part1.is_symlink()
    assert os.stat(src).st_ino == os.stat(part1).st_ino
    assert res1["parts"][0]["bytes"] == len(src_bytes)

    # Cross-volume / OSError fallback to copy2 must still succeed transparently
    monkeypatch.setattr(os, "link", lambda *a, **kw: (_ for _ in ()).throw(OSError("EXDEV")))
    dest2 = tmp_path / "parts_copy"
    res2 = media_segments.split_by_size(
        src, dest2, max_bytes=16_000_000_000, ffmpeg_path=ffmpeg, ffprobe_path=ffprobe,
    )
    part2 = dest2 / "part001.mp4"
    assert part2.is_file() and part2.read_bytes() == src_bytes
    assert os.stat(src).st_ino != os.stat(part2).st_ino
    assert res2["parts"][0]["bytes"] == len(src_bytes)


def test_q63_semantic_review_catches_lynae_cue22_and_cue69_without_false_positives(monkeypatch):
    from pathlib import Path
    from pipeline.candidates import SourceCandidate
    from pipeline.parser.srt_parser import Subtitle
    from pipeline.risk_queue import build_risk_queue, triage_risk_item

    monkeypatch.setattr(Config, "RISK_TRUST_KEEP_SCOPE", "all")
    whitelist = {"entities": frozenset(), "false_positive_words": frozenset()}

    # Lynae Cue 22: ungrounded 'slaps them' -> '打人'
    c22 = SourceCandidate(
        "lynae-22", "00:01:12,000", "00:01:16,000",
        primary_evidence="Dude, she like just slaps them with her ankles. Is that a rainbow?",
        canonical_source_text="Dude, she like just slaps them with her ankles. Is that a rainbow?",
    )
    r22_bad = build_risk_queue([c22], [Subtitle(1, c22.start, c22.end, "她好像直接拿脚踝去打人。那是彩虹吗？")], source_language="en")
    assert len(r22_bad) == 1 and "subject_object_unverified" in r22_bad[0].reasons
    assert r22_bad[0].review_required is True
    assert triage_risk_item({**r22_bad[0].to_dict(), "round2_decision": "keep", "round2_confidence": 1.0}, whitelist)[0] is False
    r22_ok = build_risk_queue([c22], [Subtitle(1, c22.start, c22.end, "她好像直接甩着脚踝打过去了。那是彩虹吗？")], source_language="en")
    assert r22_ok == []

    # Counterexample: explicit person referent ('guys') in EN must NOT false-positive
    c22_person = SourceCandidate(
        "lynae-22-person", "00:01:16,000", "00:01:20,000",
        primary_evidence="Those guys rushed in and she just slaps them away.",
        canonical_source_text="Those guys rushed in and she just slaps them away.",
    )
    r22_person = build_risk_queue([c22_person], [Subtitle(1, c22_person.start, c22_person.end, "那帮人冲过来，她直接打人把他们拍飞了。")], source_language="en")
    assert all("subject_object_unverified" not in r.reasons for r in r22_person)

    # Lynae Cue 69: 'built into' weakened to surface '做在墙上的'
    c69 = SourceCandidate(
        "lynae-69", "00:04:10,000", "00:04:15,000",
        primary_evidence="really, but it's against the wall. I think it might be built into it. Unless",
        canonical_source_text="really, but it's against the wall. I think it might be built into it. Unless",
    )
    r69_bad = build_risk_queue([c69], [Subtitle(1, c69.start, c69.end, "不过它紧贴着墙，也可能是做在墙上的。")], source_language="en")
    assert len(r69_bad) == 1 and "spatial_relation_unverified" in r69_bad[0].reasons
    assert r69_bad[0].review_required is True
    assert triage_risk_item({**r69_bad[0].to_dict(), "round2_decision": "keep", "round2_confidence": 1.0}, whitelist)[0] is False
    r69_ok = build_risk_queue([c69], [Subtitle(1, c69.start, c69.end, "不过它靠着墙，也可能是嵌在墙里的。")], source_language="en")
    assert all("spatial_relation_unverified" not in r.reasons for r in r69_ok)

    # JA & KO prompt parity
    root = Path(__file__).resolve().parents[1]
    ja_prompt = (root / "data/prompts/ja-zh-CN.txt").read_text(encoding="utf-8")
    ko_prompt = (root / "data/prompts/ko-zh-CN.txt").read_text(encoding="utf-8")
    assert "わからない" in ja_prompt and "残缺听写碎片" in ja_prompt
    assert "모르겠어" in ko_prompt and "残缺听写碎片" in ko_prompt
