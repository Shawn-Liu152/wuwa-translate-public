"""Regression tests for q62 workbench upgrade (Stage 1-3)."""
from __future__ import annotations

import pytest

from pipeline.candidates import SourceCandidate
from pipeline.config import Config
from pipeline.parser.srt_parser import Subtitle
from pipeline.risk_queue import (
    AUTOMATIC_REVIEW_REASONS,
    MANUAL_REVIEW_REASONS,
    TRIAGE_REQUIRED_HUMAN_REASONS,
    build_risk_queue,
    triage_risk_item,
)
from pipeline.translate.semantic_review import semantic_review_signals


def test_q61_mid_cue_question_with_negation_triggers_required_human_review(monkeypatch):
    monkeypatch.setattr(Config, "RISK_TRUST_KEEP_SCOPE", "all")
    source = ">> Was that pew pew? That wasn't pew pew."
    translated = "刚才传来枪声。后来枪声消失了。"
    cand = SourceCandidate(
        "lynae-47", "00:03:00,000", "00:03:04,000",
        primary_evidence=source, canonical_source_text=source,
    )
    risks = build_risk_queue([cand], [Subtitle(1, cand.start, cand.end, translated)], source_language="en")
    assert len(risks) == 1
    assert "question_mood_dropped" in risks[0].reasons
    assert risks[0].review_required is True
    assert all(sig["source_span"] in source for sig in risks[0].semantic_evidence)
    auto_resolved, _ = triage_risk_item(
        {**risks[0].to_dict(), "round2_decision": "keep", "round2_confidence": 1.0},
        {"entities": frozenset(), "false_positive_words": frozenset()},
    )
    assert auto_resolved is False


def test_mid_cue_question_counterexamples_do_not_false_positive():
    assert semantic_review_signals(
        ">> Was that pew pew? That wasn't pew pew.",
        "刚才那是枪声吗？那不是枪声。",
        "en",
    ) == []
    assert semantic_review_signals(
        "Check https://www.youtube.com/watch?v=abc123 for details.",
        "详情请看链接。",
        "en",
    ) == []
    assert semantic_review_signals(
        "[beep] Did you hear that? No way.",
        "不可能吧。",
        "en",
    ) == []


def test_nvenc_balanced_uses_p3_and_faststart_flag_controls_movflags(tmp_path):
    from pipeline import subtitle_burner as burner

    bal = burner.build_burn_command(
        burner.BurnRequest(tmp_path / "in.mp4", tmp_path / "s.srt", tmp_path / "out.mp4"),
        burner.EncoderChoice("h264_nvenc", True),
        tmp_path,
    )
    assert bal[bal.index("-preset") + 1] == "p3"
    assert bal[bal.index("-cq") + 1] == "20"
    assert "-movflags" in bal and "+faststart" in bal

    no_fs = burner.build_burn_command(
        burner.BurnRequest(
            tmp_path / "in.mp4", tmp_path / "s.srt", tmp_path / "out.mp4",
            profile="fast", concat_safe=True, faststart=False,
        ),
        burner.EncoderChoice("h264_nvenc", True),
        tmp_path,
    )
    assert no_fs[no_fs.index("-preset") + 1] == "p2"
    assert "-movflags" not in no_fs


def test_parallel_nvenc_segment_delivery_encodes_concurrently_and_preserves_order(tmp_path, monkeypatch):
    import threading
    from pipeline import media_timeline
    from pipeline import subtitle_burner as burner
    from web import jobs
    from web import segment_delivery as segments
    from web.private_cookie_store import PrivateCookieStore

    root = tmp_path / "jobs"
    root.mkdir()
    monkeypatch.setattr(jobs, "JOBS_ROOT", root)
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"exe")
    manager = jobs.JobManager(
        PrivateCookieStore(tmp_path / "cookies", legacy_jobs_root=root, enforce_os_acl=False)
    )
    try:
        ws = root / "par-nvenc"
        ws.mkdir()
        video = ws / "video.mp4"
        video.write_bytes(b"synthetic")
        sub = ws / "final.zh.srt"
        sub.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\n第一段\n\n"
            "2\n00:05:00,000 --> 00:05:01,000\n第二段\n\n"
            "3\n00:10:00,000 --> 00:10:01,000\n第三段\n",
            encoding="utf-8",
        )
        manager._save({
            "id": ws.name, "workspace": str(ws), "generation": 1,
            "status": "completed", "delivery_status": "deliverable",
            "created_at": jobs.now(), "updated_at": jobs.now(),
            "inputs": {}, "options": {"segment_pipeline": True, "segment_seconds": 300, "max_part_gb": 16},
            "artifacts": {"video": str(video), "final.zh.srt": str(sub)}, "logs": [],
        })
        monkeypatch.setattr(manager, "_storage_preflight", lambda *a, **kw: {})
        monkeypatch.setattr(manager, "_submit_burn", lambda *a: None)
        monkeypatch.setattr(burner, "check_burn_capability", lambda: burner.BurnCapability(
            True, None, None, str(fake_ffmpeg), "ffprobe", None,
        ))
        monkeypatch.setattr(burner, "select_encoder", lambda *a, **kw: burner.EncoderChoice("h264_nvenc", True))
        monkeypatch.setattr(burner, "_probe_video", lambda *a: (1920, 1080, 900.0))
        monkeypatch.setattr(media_timeline, "probe_media_duration_ms", lambda *a, **kw: 900000)

        barrier = threading.Barrier(2, timeout=5.0)
        faststart_flags = []
        active = 0
        peak = 0
        lock = threading.Lock()
        barrier_tripped = False

        def render(request, **kwargs):
            nonlocal active, peak, barrier_tripped
            with lock:
                faststart_flags.append(request.faststart)
                active += 1
                peak = max(peak, active)
                should_wait = not barrier_tripped
            if should_wait:
                try:
                    barrier.wait()  # Proves segments execute concurrently (2 NVENC workers)
                except threading.BrokenBarrierError:
                    pass
                with lock:
                    barrier_tripped = True
            request.output_path.write_bytes(f"seg:{int(request.trim.start_seconds)}".encode())
            with lock:
                active -= 1
            return burner.BurnResult(request.output_path, "h264_nvenc", request.trim.duration_seconds)

        monkeypatch.setattr(burner, "burn_subtitles", render)
        concat_order = []

        def concat(paths, out, **kwargs):
            concat_order.extend(p.read_bytes().decode() for p in paths)
            out.write_bytes(b"|".join(p.read_bytes() for p in paths))
            return {"completed": True}

        monkeypatch.setattr(segments, "concat_segments", concat)
        monkeypatch.setattr(segments, "split_by_size", lambda src, dest, **kw: (
            dest.mkdir(), (dest / "part001.mp4").write_bytes(src.read_bytes()),
            {"parts": [{"file": "part001.mp4"}]},
        )[2])

        manager.request_burned_video(ws.name)
        fp = manager._load(ws.name)["exports"]["burned_video"]["input_fingerprint"]
        manager._run_segmented_video(ws.name, fp, video, sub)
        result = manager.get(ws.name)
        assert result["exports"]["burned_video"]["status"] == "completed"
        assert faststart_flags == [False, False, False]
        assert concat_order == ["seg:0", "seg:300", "seg:600"]
    finally:
        manager.close()


def test_q61_stage3_catches_epistemic_hedge_subject_swap_and_ungrounded_character(monkeypatch):
    monkeypatch.setattr(Config, "RISK_TRUST_KEEP_SCOPE", "all")
    for reason in ("epistemic_hedge_dropped", "ungrounded_character_added"):
        assert reason in MANUAL_REVIEW_REASONS
        assert reason in TRIAGE_REQUIRED_HUMAN_REASONS
        assert reason not in AUTOMATIC_REVIEW_REASONS

    whitelist = {"entities": frozenset(), "false_positive_words": frozenset()}

    # 1. Cue 56: I don't know dropped
    c56 = SourceCandidate(
        "lynae-56", "00:03:20,000", "00:03:25,000",
        primary_evidence="Nothing. I don't know. I thought it was. It might just be the animation.",
        canonical_source_text="Nothing. I don't know. I thought it was. It might just be the animation.",
    )
    r56_bad = build_risk_queue([c56], [Subtitle(1, c56.start, c56.end, "没什么，我还以为是。说不定只是动画特效。")], source_language="en")
    assert len(r56_bad) == 1 and "epistemic_hedge_dropped" in r56_bad[0].reasons
    assert r56_bad[0].review_required is True
    assert triage_risk_item({**r56_bad[0].to_dict(), "round2_decision": "keep", "round2_confidence": 1.0}, whitelist)[0] is False
    r56_ok = build_risk_queue([c56], [Subtitle(1, c56.start, c56.end, "没什么，我也说不准，刚才还以为是呢。可能只是动画特效。")], source_language="en")
    assert r56_ok == []

    # 2. Cue 29: She's like me subject replaced with object
    c29 = SourceCandidate(
        "lynae-29", "00:01:40,000", "00:01:45,000",
        primary_evidence="vanity table. She's like me for real. For real. It's kind of messy. Wait.",
        canonical_source_text="vanity table. She's like me for real. For real. It's kind of messy. Wait.",
    )
    r29_bad = build_risk_queue([c29], [Subtitle(1, c29.start, c29.end, "梳妆台也太像我的了，真的。还有点乱。等等。")], source_language="en")
    assert len(r29_bad) == 1 and "subject_object_unverified" in r29_bad[0].reasons
    assert r29_bad[0].review_required is True
    r29_ok = build_risk_queue([c29], [Subtitle(1, c29.start, c29.end, "梳妆台啊。她跟我真像，也有点乱。等等。")], source_language="en")
    assert r29_ok == []

    # 3. Cue 87: ASR fragment 'La.' guessed into character name '琳奈'
    c87 = SourceCandidate(
        "lynae-87", "00:06:10,000", "00:06:15,000",
        primary_evidence="wasn't going to be a long one, but still. La. She's so pretty. [laughter]",
        canonical_source_text="wasn't going to be a long one, but still. La. She's so pretty. [laughter]",
    )
    r87_bad = build_risk_queue(
        [c87],
        [Subtitle(1, c87.start, c87.end, "我知道它不会太长，可还是不够看。琳奈也太好看了。（笑）")],
        person_glossary={"Lynae": "琳奈"},
        source_language="en",
    )
    assert len(r87_bad) == 1 and "ungrounded_character_added" in r87_bad[0].reasons
    assert r87_bad[0].review_required is True
    assert triage_risk_item({**r87_bad[0].to_dict(), "round2_decision": "keep", "round2_confidence": 1.0}, whitelist)[0] is False
    r87_ok = build_risk_queue(
        [c87],
        [Subtitle(1, c87.start, c87.end, "我知道它不会太长，可还是不够看。她好漂亮啊。（笑）")],
        person_glossary={"Lynae": "琳奈"},
        source_language="en",
    )
    assert all("ungrounded_character_added" not in r.reasons for r in r87_ok)

    # Counterexample: character explicitly mentioned in immediately preceding cue without broken fragment
    c_prev = SourceCandidate(
        "prev", "00:06:00,000", "00:06:04,000",
        primary_evidence="Look at Lynae right now!",
        canonical_source_text="Look at Lynae right now!",
    )
    c_next = SourceCandidate(
        "next", "00:06:04,000", "00:06:08,000",
        primary_evidence="She is so fast!",
        canonical_source_text="She is so fast!",
    )
    r_ctx = build_risk_queue(
        [c_prev, c_next],
        [
            Subtitle(1, c_prev.start, c_prev.end, "快看琳奈！"),
            Subtitle(2, c_next.start, c_next.end, "琳奈速度太快了！"),
        ],
        person_glossary={"Lynae": "琳奈"},
        source_language="en",
    )
    next_risk = next((r for r in r_ctx if r.key == "next"), None)
    assert next_risk is not None and "ungrounded_character_added" not in next_risk.reasons


def test_q62_semantic_guidance_and_prompt_cover_reaction_lessons():
    from pathlib import Path
    from pipeline.translate.semantic_guidance import source_semantic_guidance

    assert source_semantic_guidance("She is here.", "en") == []
    assert any("不确定" in n["explanation"] for n in source_semantic_guidance("I don't know if that worked.", "en"))
    assert any("人称代词主语" in n["explanation"] for n in source_semantic_guidance("She's like me for real.", "en"))
    assert any("嵌入" in n["explanation"] for n in source_semantic_guidance("It might be built into the wall.", "en"))
    assert any("群体类别" in n["explanation"] for n in source_semantic_guidance("Is she going to be one of them?", "en"))

    prompt_text = (Path(__file__).resolve().parents[1] / "data/prompts/en-zh-CN.txt").read_text(encoding="utf-8")
    for phrase in ("built into", "I don't know", "She's/He's like me", "one of them"):
        assert phrase in prompt_text


