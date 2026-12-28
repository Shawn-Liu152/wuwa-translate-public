"""Deterministic regressions; only a local fake HTTP server is contacted."""
import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pipeline import long_video
from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.parser.srt_parser import Subtitle, save_srt, parse_srt, ms_to_timestamp, timestamp_to_ms
from pipeline.pipeline_manifest import load_manifest, save_manifest, set_batch
from pipeline.source_quality import assess_source_srt
from pipeline.translate.llm import OpenAICompatibleTranslator, LLMTransientError


def cue(i, start, end, text="This is a complete sentence."):
    return Subtitle(i, ms_to_timestamp(start), ms_to_timestamp(end), text)


def risks(count=25):
    return [{"subtitle_id": i, "key": f"risk-{i}", "source_language": "en",
             "english": f"Fix {i}", "translated": f"旧译文 {i}",
             "reasons": ["term_mismatch"]} for i in range(1, count + 1)]


class Translator:
    def _call_api(self, prompt):
        rows = json.loads(prompt)["items"]
        return json.dumps({"results": [{"id": row["id"], "decision": "keep",
            "text": row["round1_chinese"], "confidence": .95, "reason": "原译准确"}
            for row in rows]}, ensure_ascii=False), 1, 1


def test_overlap_index_matches_original_for_nested_unsorted_and_boundaries():
    rng = random.Random(14)
    rows = [cue(i, rng.randrange(5000), rng.randrange(5000)) for i in range(200)]
    rows += [cue(201, 0, 10000), cue(202, 1000, 2000), cue(203, 2000, 3000)]
    rng.shuffle(rows)
    index = long_video._OverlapIndex(rows)
    for start, end in [(0, 1), (1000, 2000), (2000, 3000)] + [
        (rng.randrange(5000), rng.randrange(5000)) for _ in range(40)
    ]:
        reference = [{"start": row.start, "end": row.end} for row in rows
                     if timestamp_to_ms(row.end) > start and timestamp_to_ms(row.start) < end]
        assert index.spans(start, end) == reference


def test_union_cache_requires_matching_scope_and_unchanged_outputs(tmp_path, monkeypatch):
    primary, secondary, target = [tmp_path / name for name in ("p.srt", "s.srt", "u.srt")]
    display = tmp_path / "display.json"
    save_srt(str(primary), [cue(1, 1000, 3000)])
    secondary.write_text("", encoding="utf-8")
    args = (str(primary), str(secondary), str(target))
    original, _, _ = long_video._write_union(*args, display_map_path=str(display),
                                            video_context={"clip_start_ms": 1000})
    build = long_video.build_source_union
    def forbidden(*a, **kw):
        raise AssertionError("Cached preparation must not rebuild sources")
    monkeypatch.setattr(long_video, "build_source_union", forbidden)
    restored, _, _ = long_video._write_union(*args, display_map_path=str(display), resume=True,
                                            video_context={"clip_start_ms": 1000})
    assert [x.to_dict() for x in restored] == [x.to_dict() for x in original]
    with pytest.raises(AssertionError):
        long_video._write_union(*args, display_map_path=str(display), resume=True,
                               video_context={"clip_start_ms": 2000})
    display.write_text("{}", encoding="utf-8")
    with pytest.raises(AssertionError):
        long_video._write_union(*args, display_map_path=str(display), resume=True,
                               video_context={"clip_start_ms": 1000})
    monkeypatch.setattr(long_video, "build_source_union", build)


def test_counter_preserves_repeated_phrase_quality(tmp_path):
    path = tmp_path / "source.srt"
    rows = [cue(i, i * 2000, i * 2000 + 1800, "Repeated long phrase." if i < 4 else "Different.")
            for i in range(1, 5)]
    save_srt(str(path), rows)
    result = assess_source_srt(path)
    assert result.hallucination_loop_ratio == .75
    assert result.unique_ratio == .5


def test_combined_resume_parallelizes_only_missing_ids_and_keeps_partial(tmp_path, monkeypatch):
    source, target = tmp_path / "risk.json", tmp_path / "manifest.json"
    source.write_text("{}", encoding="utf-8")
    rows = risks(25)
    monkeypatch.setattr(long_video, "_load_glossary", lambda *a, **kw: {})
    monkeypatch.setattr(long_video, "create_translator", lambda **kw: Translator())
    long_video._round_two(rows, "test", "key", "wuwa", input_path=str(source), manifest_path=str(target))
    saved = load_manifest(str(target))
    for index in (0, 1):
        record = saved["batches"][str(index)]
        set_batch(saved, str(index), "failed", results=record["results"][:-1])
    saved["status"] = "partial"
    save_manifest(str(target), saved)
    barrier = threading.Barrier(2)
    calls = []
    class Recovery(Translator):
        def _call_api(self, prompt):
            calls.append([row["id"] for row in json.loads(prompt)["items"]])
            barrier.wait(timeout=3)
            return super()._call_api(prompt)
    monkeypatch.setattr(long_video, "create_translator", lambda **kw: Recovery())
    result = long_video._round_two(rows, "test", "key", "wuwa", input_path=str(source),
                                   manifest_path=str(target), resume=True)
    assert len(result) == 25
    assert sorted(calls) == [[8], [16]]
    resumed = load_manifest(str(target))
    assert resumed["status"] == "completed"
    assert resumed["metrics"]["resumed_batches_skipped"] == 2
    assert resumed["batches"]["0"]["metrics"]["response_attempts"] == 2


def test_fully_cached_resume_has_no_preflight_or_requests(tmp_path, monkeypatch):
    source, target = tmp_path / "risk.json", tmp_path / "manifest.json"
    source.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(long_video, "_load_glossary", lambda *a, **kw: {})
    monkeypatch.setattr(long_video, "create_translator", lambda **kw: Translator())
    expected = long_video._round_two(risks(), "test", "key", "wuwa", input_path=str(source), manifest_path=str(target))
    monkeypatch.setattr(long_video, "create_translator", lambda **kw: pytest.fail("No paid preflight on complete restore"))
    actual = long_video._round_two(risks(), "test", "key", "wuwa", input_path=str(source), manifest_path=str(target), resume=True)
    assert actual == expected


def test_changed_source_same_id_key_does_not_reuse_new_checkpoint(tmp_path):
    source = tmp_path / "risk.json"
    source.write_text("{}", encoding="utf-8")
    row = risks(1)[0]
    saved = long_video._create_round_two_manifest(str(source), {"schema": long_video.ROUND_TWO_SCHEMA},
        [row], {1: {"id": 1, "decision": "keep", "text": "旧", "confidence": .95, "reason": "保留"}})
    assert long_video._round_two_reusable_results(saved, [row])
    assert not long_video._round_two_reusable_results(saved, [{**row, "english": "Different source"}])


def test_request_deadline_interrupts_silent_stream_without_waiting_read_timeout():
    calls = []
    release = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append(1)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.flush()
            release.wait(3)
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.01), daemon=True)
    thread.start()
    translator = OpenAICompatibleTranslator(api_key="local-test", model="test",
        base_url=f"http://127.0.0.1:{server.server_port}/v1", stream_deadline_seconds=.5,
        request_deadline_seconds=.5,
        disable_thinking="off")
    import httpx
    translator._http_client = httpx.Client(trust_env=False, limits=httpx.Limits(max_keepalive_connections=0))
    started = time.monotonic()
    try:
        with pytest.raises(LLMTransientError):
            translator._request_api("local fake only", attempts=3)
        assert time.monotonic() - started < 1.5
        assert len(calls) == 1
    finally:
        translator.close()
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(1)


def test_shared_batch_budget_exhaustion_does_not_leak_to_next_batch():
    translator = OpenAICompatibleTranslator(api_key="local-test", model="test",
        base_url="http://127.0.0.1:1/v1", disable_thinking="off")
    expired = {"deadline": time.monotonic() - 1, "remaining_attempts": 6}
    try:
        with pytest.raises(LLMTransientError):
            translator.call_with_batch_budget("never sent", expired)
        assert getattr(translator._budget_tls, "batch", None) is None
        assert getattr(translator._budget_tls, "request_deadline", None) is None
        with translator.batch_budget():
            translator._check_cancelled()
    finally:
        translator.close()


def test_queue_aggregates_provenance_and_constraints_without_mutating_records():
    row = risks(1)[0]
    other = {**row, "key": "entity_guard:risk-1", "reasons": ["unknown_entity:Mira"],
             "term_hints": {"Mira": "米拉"}}
    original = json.dumps([row, other], sort_keys=True)
    merged = long_video._aggregate_round_two_items([row, other])
    assert len(merged) == 1
    assert set(merged[0]["reasons"]) == {"term_mismatch", "unknown_entity:Mira"}
    assert merged[0]["term_hints"] == {"Mira": "米拉"}
    assert len(merged[0]["risk_keys"]) == 2
    assert json.dumps([row, other], sort_keys=True) == original
    conflicting = long_video._aggregate_round_two_items([row, {**other, "english": "Other canonical"}])[0]
    assert conflicting["review_input_conflict"]
    assert not long_video._requires_blocking_round_two(conflicting)


@pytest.mark.parametrize("word", ["All", "Just", "Now", "Not", "Even", "Have", "Does"])
def test_ordinary_titlecase_word_is_not_unknown_entity(word):
    assert not resolve_entity_candidates(f"{word} something happens.", {}, source_language="en")
    assert resolve_entity_candidates("Rulah is waiting.", {}, source_language="en")


def test_duration_over_does_not_force_rover_hint():
    merged = long_video._aggregate_round_two_items([{**risks(1)[0],
        "english": "It was true over a decade ago.", "term_hints": {"Over": "漂泊者"}}])[0]
    assert not merged["term_hints"]


def replace_decision(source_span, before, after, text, kind="entity"):
    return {"decision": "replace", "text": text, "confidence": .99, "reason": "证据",
            "errors": [{"type": kind, "severity": "major", "source_span": source_span,
                        "translation_span": before, "replacement": after}]}


def test_reviewer_cannot_change_correct_task_bound_name_back_to_asr_alias():
    row = {**risks(1)[0], "english": "Deliver into Sheen's hands.",
           "translated": "交到心的手中。", "reasons": ["unknown_entity:Sheen"],
           "term_hints": {"Sheen": "心"}}
    result = long_video._evaluate_round_two_decision(row,
        replace_decision("Sheen", "心", "Sheen", "交到Sheen的手中。"), {})
    assert not result["accepted"]
    assert "verified_term_dropped:Sheen" in result["validation_reasons"]
    assert "unverified_entity_introduced:Sheen" in result["validation_reasons"]


def test_reviewer_cannot_introduce_owner_from_uncertain_school_asr():
    row = {**risks(1)[0], "english": "A Marshall school.", "translated": "一所武馆。",
           "reasons": ["unknown_entity:Marshall"]}
    result = long_video._evaluate_round_two_decision(row,
        replace_decision("Marshall school", "武馆", "Marshall的武馆", "一所Marshall的武馆。", "ownership"), {})
    assert not result["accepted"]
    assert "unverified_entity_introduced:Marshall" in result["validation_reasons"]


def test_reviewer_cannot_literalize_goat_praise_but_literal_goat_is_unchanged():
    row = {**risks(1)[0], "english": "Everyone is the GOAT.", "translated": "大家都是GOAT。",
           "reasons": ["unknown_entity"]}
    result = long_video._evaluate_round_two_decision(row,
        replace_decision("GOAT", "GOAT", "山羊", "大家都是山羊。", "word_sense"), {})
    assert not result["accepted"]
    assert "goat_praise_literalized" in result["validation_reasons"]
    literal = {**row, "english": "This goat lives on the farm.", "translated": "这只山羊生活在农场。", "reasons": []}
    assert long_video._evaluate_round_two_decision(literal, {"decision": "keep", "text": literal["translated"]}, {})["accepted"]


def test_verified_new_name_patch_is_preserved_and_plain_max_can_replace_invented_fullname():
    row = {**risks(1)[0], "english": "Mira is waiting.", "translated": "米拉在等。",
           "term_hints": {"Mira": "米拉"}, "reasons": ["unknown_entity"]}
    result = long_video._evaluate_round_two_decision(row,
        replace_decision("waiting", "在等", "在等待", "米拉在等待。", "word_sense"), {})
    assert result["accepted"]
    max_row = {**row, "english": "Max has one title.", "translated": "维斯塔潘有一个头衔。",
               "term_hints": {}}
    result = long_video._evaluate_round_two_decision(max_row,
        replace_decision("Max", "维斯塔潘", "Max", "Max有一个头衔。"), {})
    assert result["accepted"]


def test_local_evidence_clips_media_and_persists_original_coordinates(tmp_path, monkeypatch):
    source, results = tmp_path / "risk.json", tmp_path / "results.json"
    row = {**risks(1)[0], "start": "01:08:01,000", "end": "01:08:03,000",
           "needs_audio_evidence": True}
    monkeypatch.setattr(long_video, "load_generated_risks", lambda path: [row])
    source.write_text("{}", encoding="utf-8")
    captured = []
    def fake_worker(command, cancel_check):
        windows = json.loads((tmp_path / "evidence/windows.json").read_text(encoding="utf-8"))
        captured.extend(windows)
        save_srt(windows[0]["output"], [cue(1, 500, 1500, "Independent evidence.")])
        return 0
    monkeypatch.setattr(long_video, "_run_cancellable", fake_worker)
    long_video._collect_local_evidence("clip.mp4", str(source), str(results), str(tmp_path / "evidence"),
        "test", media_offset_ms=4080000, media_end_ms=4090000)
    assert captured[0]["start"] == 0
    assert captured[0]["end"] == 4.5
    evidence = parse_srt(captured[0]["output"])
    assert timestamp_to_ms(evidence[0].start) == 4080500
    assert timestamp_to_ms(evidence[0].end) == 4081500
