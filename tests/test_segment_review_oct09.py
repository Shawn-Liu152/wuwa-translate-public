from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import long_video as lv
from pipeline.candidates import SourceCandidate
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt
from pipeline.preprocess.cue_classifier import CueClass
from pipeline.segment_review import SegmentReviewCollector, plan_segments


def row(source_id, start, end, text):
    return Subtitle(source_id, start, end, text)


def setup_review(tmp_path, monkeypatch, rows, language="en"):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "music.txt").write_text("[Music]\n", encoding="utf-8")
    for name in ("_load_review_glossary", "_load_person_glossary", "_load_glossary"):
        monkeypatch.setattr(lv, name, lambda *a, **k: {})
    monkeypatch.setattr(lv, "_add_fuzzy_name_hints", lambda glossary, *a, **k: glossary)
    monkeypatch.setattr(lv, "_source_matched_person_aliases", lambda *a, **k: {})
    paths = lv._stage_paths(str(tmp_path / "final.zh.srt"), language)
    save_srt(paths["union"], rows)
    candidates = [SourceCandidate(
        key=f"source-{r.id}", start=r.start, end=r.end,
        primary_evidence=r.text, secondary_evidence=r.text,
        canonical_source_text=r.text, source_language=language,
    ) for r in rows]
    return paths, candidates, str(data)


def test_original_extent_and_overlap_safe_cuts():
    rows = [row(1, "00:35:05,000", "00:35:12,000", "Hello"),
            row(2, "00:35:10,000", "00:35:18,000", "Again"),
            row(3, "00:35:25,000", "00:35:30,000", "Bye")]
    segments = plan_segments(rows, 10, {"clip_start_ms": 2100000, "clip_end_ms": 2160000})
    assert segments == [
        {"index": 0, "start_seconds": 2100, "end_seconds": 2118, "source_ids": [1, 2]},
        {"index": 1, "start_seconds": 2118, "end_seconds": 2160, "source_ids": [3]},
    ]
    assert plan_segments(rows, 900, {"duration_seconds": 3000})[-1]["end_seconds"] == 3000


def test_incomplete_batches_cannot_create_candidate(tmp_path, monkeypatch):
    rows = [row(1, "00:00:00,000", "00:00:05,000", "Hello")]
    paths, candidates, data = setup_review(tmp_path, monkeypatch, rows)
    calls = []
    collector = SegmentReviewCollector(rows, rows, paths, {}, 900, {},
        lambda *a: calls.append(a), calls.append, lv._stage_paths)
    with pytest.raises(ValueError, match="complete"):
        collector.batch_ready({"source_ids": [1], "results": []})
    assert calls == []


def test_early_candidate_shared_correction_context_and_final_regression(tmp_path, monkeypatch):
    rows = [row(1, "00:35:00,000", "00:35:05,000", "I have 2 apples"),
            row(2, "00:35:10,000", "00:35:15,000", "Hello")]
    paths, candidates, data = setup_review(tmp_path, monkeypatch, rows)
    payloads = []
    full_results = [row(1, rows[0].start, rows[0].end, "我有3个苹果"),
                    row(2, rows[1].start, rows[1].end, "你好")]
    def finalize(part_paths, translated, ids):
        return lv._finalize_translation(part_paths, candidates, 2, 2,
            data_dir=data, canonical_rows=rows, target_ids=set(ids))
    collector = SegmentReviewCollector(rows, rows, paths, {}, 5,
        {"clip_start_ms": 2100000, "clip_end_ms": 2120000}, finalize, payloads.append, lv._stage_paths)
    collector.batch_ready({"source_ids": [1], "results": [SimpleNamespace(id=1, translated="我有3个苹果")]})
    assert len(payloads) == 1  # second batch has not returned yet
    first = payloads[0]
    assert first["start_seconds"] == 2100
    assert first["candidate_only"] is True
    assert "2" in parse_srt(first["srt_path"])[0].text
    import json
    risks = json.loads(Path(first["risks_path"]).read_text(encoding="utf-8"))["items"]
    assert risks[0]["neighbor_after"]["source_text"] == "Hello"
    assert risks[0]["neighbor_after"]["round1_chinese"] == ""
    save_srt(paths["round1"], full_results)
    assert lv._finalize_translation(paths, candidates, 2, 2, data_dir=data) == 0
    assert parse_srt(first["srt_path"])[0].text == parse_srt(paths["final"])[0].text
    collector.batch_ready({"source_ids": [2], "results": [SimpleNamespace(id=2, translated="你好")]})
    assert len(payloads) == 2
    collector.batch_ready({"source_ids": [1], "results": [SimpleNamespace(id=1, translated="我有3个苹果")]})
    assert len(payloads) == 2  # restored repeat is idempotent


def test_bypass_classes_and_required_semantic_risk(tmp_path, monkeypatch):
    rows = [row(1, "00:00:00,000", "00:00:05,000", "请继续"),
            row(2, "00:00:06,000", "00:00:10,000", "[Music]"),
            row(3, "00:00:12,000", "00:00:15,000", "I did not get it")]
    paths, candidates, data = setup_review(tmp_path, monkeypatch, rows)
    classes = {1: CueClass.ALREADY_ZH, 2: CueClass.MUSIC_SFX, 3: CueClass.ENGLISH_REACTION}
    payloads = []
    def finalize(part_paths, translated, ids):
        return lv._finalize_translation(part_paths, candidates, 3, 3,
            data_dir=data, canonical_rows=rows, target_ids=set(ids), cue_classes=classes)
    collector = SegmentReviewCollector(rows, [rows[-1]], paths, classes, 900, {},
        finalize, payloads.append, lv._stage_paths)
    collector.emit_ready()
    assert not payloads
    collector.batch_ready({"source_ids": [3], "results": [SimpleNamespace(id=3, translated="我拿到了")]})
    assert payloads[0]["review_required"] is True
    output = parse_srt(payloads[0]["srt_path"])
    assert output[0].text == "请继续"
    assert not any("Music" in item.text for item in output)


@pytest.mark.parametrize("language,source", [("ja", "もう行きます"), ("ko", "이제 갈게요")])
def test_shared_candidate_runs_arbitration_with_full_sources(tmp_path, monkeypatch, language, source):
    rows = [row(1, "00:00:00,000", "00:00:05,000", source),
            row(2, "00:00:10,000", "00:00:15,000", source)]
    paths, candidates, data = setup_review(tmp_path, monkeypatch, rows, language)
    seen = []
    actual = lv._merge_arbitration_risks
    def arbitrate(risks, full_candidates, translated, *a, **k):
        seen.append((len(full_candidates), [s.id for s in translated]))
        return actual(risks, full_candidates, translated, *a, **k)
    monkeypatch.setattr(lv, "_merge_arbitration_risks", arbitrate)
    save_srt(paths["round1"], [row(1, rows[0].start, rows[0].end, "我这就去")])
    lv._finalize_translation(paths, candidates, 2, 2, data_dir=data,
        source_language=language, canonical_rows=rows, target_ids={1})
    assert seen == [(2, [1])]


def test_run_long_video_wires_early_batch_callback_and_parallelism(tmp_path, monkeypatch):
    from pipeline import main
    rows = [row(1, "00:35:00,000", "00:35:05,000", "Hello"),
            row(2, "00:35:10,000", "00:35:15,000", "Goodbye")]
    paths, candidates, data = setup_review(tmp_path, monkeypatch, rows)
    def union(*a, **k):
        save_srt(a[2], rows)
        return candidates, 2, 2
    monkeypatch.setattr(lv, "_write_union", union)
    payloads = []
    def translate(input_path, output_path, **kwargs):
        assert kwargs["translation_parallelism"] == 2
        callback = kwargs["batch_ready_callback"]
        callback({"source_ids": [1], "results": [SimpleNamespace(id=1, translated="你好")], "restored": True})
        assert len(payloads) == 1
        callback({"source_ids": [2], "results": [SimpleNamespace(id=2, translated="再见")], "restored": False})
        save_srt(output_path, [row(r.id, r.start, r.end, text) for r, text in zip(rows, ["你好", "再见"])])
        return 0
    monkeypatch.setattr(main, "run_pipeline", translate)
    assert lv.run_long_video("unused-primary", "unused-secondary", paths["final"],
        "fake-model", "fake-key", 2, "wuwa", False, data_dir=data,
        translation_parallelism=2, segment_ready_callback=payloads.append, segment_seconds=5,
        video_context={"clip_start_ms": 2100000, "clip_end_ms": 2120000}) == 0
    assert len(payloads) == 2
    assert payloads[-1]["end_seconds"] == 2120


@pytest.mark.parametrize("language,source", [("ja", "こんにちは"), ("ko", "안녕하세요")])
def test_multilingual_skipped_music_does_not_wait_for_absent_batch(tmp_path, monkeypatch, language, source):
    from pipeline import main
    from pipeline.preprocess import source_reconstruction
    rows = [row(1, "00:00:00,000", "00:00:02,000", "[Music]"),
            row(2, "00:00:05,000", "00:00:10,000", source)]
    paths, candidates, data = setup_review(tmp_path, monkeypatch, rows, language)
    def union(*a, **k):
        save_srt(a[2], rows)
        return candidates, 2, 2
    monkeypatch.setattr(lv, "_write_union", union)
    monkeypatch.setattr(source_reconstruction, "should_reconstruct", lambda unit: False)
    callbacks = []
    def translate(input_path, output_path, **kwargs):
        kwargs["batch_ready_callback"]({"source_ids": [2], "results": [SimpleNamespace(id=2, translated="你好")]})
        assert len(callbacks) == 1
        save_srt(output_path, [row(2, rows[1].start, rows[1].end, "你好")])
        return 0
    monkeypatch.setattr(main, "run_pipeline", translate)
    lv.run_long_video("primary", "secondary", paths["final"], "fake", "fake", 2,
        "wuwa", False, data_dir=data, source_language=language,
        segment_ready_callback=callbacks.append)
    assert callbacks[0]["source_ids"] == [1, 2]
    assert [item.text for item in parse_srt(callbacks[0]["srt_path"])] == ["你好"]
