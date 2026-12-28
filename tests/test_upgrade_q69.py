"""Regression tests for q69 upgrades (music cues, en_entity_normalize speed/exactness,
WuWa 2.2/2.6 tricky terms & whitelists, progress flicker & httpx log filtering).
"""
from __future__ import annotations

import json
import logging
import random
from pathlib import Path
from unittest.mock import patch

import pytest

from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.preprocess.cue_classifier import CueClass, classify_cue
from pipeline.preprocess.en_entity_normalize import (
    _edit_distance,
    _load_en_glossary,
    _myers_distance,
    _myers_peq,
    normalize_en_entities,
)
from pipeline.preprocess.music import load_music_detector, strip_music_annotations
from web import jobs as jobs_module
from web.private_cookie_store import PrivateCookieStore


REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# q69-A: Bare stage-direction music cues
# ---------------------------------------------------------------------------
def test_q69_bare_stage_music_cues_classified_as_music_sfx():
    detector = load_music_detector()
    for cue in (
        "Piano music plays",
        "Piano music plays.",
        ">> Piano music plays",
        "Soft piano music plays",
        "Soft music plays softly",
        "Dramatic orchestral music fades out",
        "Suspenseful music playing in the background",
        "Music plays",
        "Music fades in",
        "Music stops.",
        "[Piano music]",
        "[Piano music plays]",
        "(Gentle violin music swells)",
    ):
        assert detector.is_pure_music(cue) is True, cue
        assert detector.strip_markers(cue) == "", cue
        assert classify_cue(cue, music_detector=detector) == CueClass.MUSIC_SFX, cue


def test_q69_spoken_dialogue_about_music_is_never_stripped():
    detector = load_music_detector()
    for spoken in (
        "I love piano music.",
        "Music itself holds no emotion.",
        "listening to my music?",
        "This music plays in the trailer.",
        "The music stops here.",
        "Piano music.",
        "What kind of music plays in Rinascita?",
        "我喜欢激昂的鼓点音乐。",
    ):
        assert detector.is_pure_music(spoken) is False, spoken
        assert strip_music_annotations(spoken) == spoken, spoken
        assert classify_cue(spoken, music_detector=detector) != CueClass.MUSIC_SFX, spoken


def test_q69_wrapped_stage_music_stripped_inline_keeping_speech():
    assert strip_music_annotations("Wait [Piano music plays] listen!") == "Wait listen!"
    assert strip_music_annotations("Hello (Soft music fades out) Rover.") == "Hello Rover."


# ---------------------------------------------------------------------------
# q69-B: Myers bit-parallel Levenshtein exactness & index cache hygiene
# ---------------------------------------------------------------------------
def test_q69_myers_distance_matches_naive_edit_distance_exactly():
    rng = random.Random(20261208)
    alphabet = "abcdefghij"
    fixed_pairs = [
        ("", ""),
        ("", "abc"),
        ("abc", ""),
        ("rover", "rover"),
        ("froolova", "phrolova"),
        ("jingran", "jinran"),
        ("cantarella", "caterella"),
        ("aaaa", "aaaaaa"),
        ("ab", "acb"),
    ]
    for left, right in fixed_pairs:
        m, all_ones, high_bit, peq = _myers_peq(right)
        assert _myers_distance(left, m, all_ones, high_bit, peq) == _edit_distance(left, right)

    for _ in range(500):
        a = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 14)))
        b = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 14)))
        m, all_ones, high_bit, peq = _myers_peq(b)
        assert _myers_distance(a, m, all_ones, high_bit, peq) == _edit_distance(a, b)


def test_q69_custom_glossary_mutation_never_uses_stale_index():
    glossary = {"Phrolova": "弗洛洛"}
    first = normalize_en_entities("cantarella met phrolova", glossary=glossary)
    assert first.text == "cantarella met Phrolova"

    glossary["Cantarella"] = "坎特蕾拉"
    second = normalize_en_entities("cantarella met phrolova", glossary=glossary)
    assert second.text == "Cantarella met Phrolova"
    assert set(second.canonical) == {"Cantarella", "Phrolova"}


def test_q69_default_glossary_index_respects_cache_clear():
    first = normalize_en_entities("phrolova and rover")
    assert "Phrolova" in first.text and "Rover" in first.text
    _load_en_glossary.cache_clear()
    second = normalize_en_entities("phrolova and rover")
    assert second == first


# ---------------------------------------------------------------------------
# q69-C: WuWa 2.2/2.6 tricky terms, Discord external entity & ordinary words
# ---------------------------------------------------------------------------
def test_q69_tricky_terms_contain_wuwa_22_26_entries_without_duplicates():
    entries = json.loads((REPO_ROOT / "data" / "tricky_terms.json").read_text(encoding="utf-8"))
    by_folded: dict[str, str] = {}
    for entry in entries:
        folded = entry["pattern"].casefold()
        assert folded not in by_folded, f"Duplicate tricky_terms pattern: {entry['pattern']}"
        by_folded[folded] = entry["correct"]

    expected = {
        "weathering race": "鸣潮",
        "galbra": "嘉贝莉娜",
        "arsenosa": "阿西诺萨",
        "aosa": "阿西诺萨",
        "vesalia": "翡萨烈",
        "thesalia": "翡萨烈",
        "thesalias": "翡萨烈",
        "thranodian": "鸣式",
        "thranodians": "鸣式",
        "threnodean": "鸣式",
        "sonorosphere": "索诺拉",
        "tacit marks": "声痕",
        "tacit mark": "声痕",
        "tacit discords": "残象",
        "tacit discord": "残象",
        "tacit field": "无音区",
        "kartithia": "卡提希娅",
        "riniceta": "黎那汐塔",
        "raguna": "拉古那",
        "jinjo": "今州",
        "avonoleum": "阿维纽林",
    }
    for pattern, correct in expected.items():
        assert by_folded.get(pattern) == correct, (pattern, by_folded.get(pattern))


def test_q69_discord_and_ordinary_words_noise_reduction_preserves_tacet_discord():
    ext = json.loads((REPO_ROOT / "data" / "external_entities.json").read_text(encoding="utf-8"))
    assert "Discord" in ext["entities"]

    glossary = {"Tacet Discord": "残象", "Cantarella": "坎特蕾拉"}
    for word in (
        "Smash", "Touches", "Dirt", "Blaze", "Purged", "Yet",
        "Abandoned", "Baby", "Magnet", "Private", "Iron", "Discord",
    ):
        cands = resolve_entity_candidates(
            f"{word} right there on screen.",
            glossary,
            source_language="en",
        )
        assert not any(c["surface"].casefold() == word.casefold() for c in cands), (word, cands)

    # Tacet Discord MUST still resolve via verified glossary before single-word filter
    td_cands = resolve_entity_candidates(
        "A Tacet Discord appeared near the ruins.",
        glossary,
        source_language="en",
    )
    assert any(
        c["surface"] == "Tacet Discord" and c["official_target"] == "残象"
        for c in td_cands
    ), td_cands


# ---------------------------------------------------------------------------
# q69-D: Progress flicker fix & httpx INFO log filtering in web/jobs.py
# ---------------------------------------------------------------------------
@pytest.fixture
def q69_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "jobs"
    root.mkdir()
    monkeypatch.setattr(jobs_module, "JOBS_ROOT", root)
    monkeypatch.setattr(
        jobs_module, "TRANSLATION_MEMORY_PATH",
        tmp_path / "translation-memory.json",
    )
    instance = jobs_module.JobManager(
        PrivateCookieStore(
            tmp_path / "private-cookies",
            legacy_jobs_root=root,
            enforce_os_acl=False,
        )
    )
    yield instance
    instance.close()


def _seed_job(manager: jobs_module.JobManager, tmp_path: Path, *, job_id: str = "q69job") -> dict:
    workspace = tmp_path / "jobs" / job_id
    workspace.mkdir(parents=True, exist_ok=True)
    srt = "1\n00:00:01,000 --> 00:00:03,000\nHello Rover.\n"
    capcut = workspace / "capcut.en.srt"
    whisper = workspace / "whisper.en.srt"
    capcut.write_text(srt, encoding="utf-8")
    whisper.write_text(srt, encoding="utf-8")
    job = {
        "id": job_id,
        "created_at": jobs_module.now(),
        "updated_at": jobs_module.now(),
        "status": "running",
        "stage": "Test",
        "progress": {"completed": 0, "total": 0},
        "inputs": {"capcut_en": str(capcut), "whisper_en": str(whisper)},
        "options": {
            "dry_run": True,
            "model": "test",
            "base_url": "",
            "batch_size": 1,
            "game": "wuwa",
            "local_whisper": False,
        },
        "generation": 1,
        "workspace": str(workspace),
        "artifacts": {},
        "logs": [],
        "error": None,
    }
    manager._save(job)
    return job


def test_q69_pipeline_log_handler_filters_httpx_info_but_keeps_warning_and_main(
    q69_manager: jobs_module.JobManager, tmp_path: Path,
):
    job = _seed_job(q69_manager, tmp_path, job_id="q69httpx")
    job_id, gen = job["id"], job["generation"]
    handler = q69_manager._pipeline_log_handler(job_id, gen)

    httpx_logger = logging.getLogger("httpx")
    main_logger = logging.getLogger("main")
    prev_httpx, prev_main = httpx_logger.level, main_logger.level
    httpx_logger.addHandler(handler)
    main_logger.addHandler(handler)
    httpx_logger.setLevel(logging.INFO)
    main_logger.setLevel(logging.INFO)
    try:
        httpx_logger.info("HTTP Request: POST https://example.com/v1/chat/completions 200 OK")
        httpx_logger.warning("HTTP transport retry warning")
        main_logger.info("Batch 1 completed")
    finally:
        httpx_logger.removeHandler(handler)
        main_logger.removeHandler(handler)
        httpx_logger.setLevel(prev_httpx)
        main_logger.setLevel(prev_main)

    messages = [entry["message"] for entry in q69_manager.get(job_id)["logs"]]
    assert not any("200 OK" in m for m in messages), messages
    assert any("HTTP transport retry warning" in m for m in messages), messages
    assert any("Batch 1 completed" in m for m in messages), messages


def test_q69_progress_callback_does_not_clobber_detailed_progress_counts(
    q69_manager: jobs_module.JobManager, tmp_path: Path,
):
    job = _seed_job(q69_manager, tmp_path, job_id="q69prog")
    job_id, gen = job["id"], job["generation"]
    observed_progress: list[dict] = []

    def fake_run_long_video(**kwargs):
        progress_cb = kwargs["progress_callback"]
        detail_cb = kwargs["progress_detail_callback"]
        progress_cb(0, 10)
        detail_cb({"processed": 0, "successful": 0, "failed": 0, "pending": 10, "total": 10})
        detail_cb({"processed": 4, "successful": 4, "failed": 0, "pending": 6, "total": 10})
        progress_cb(5, 10)
        observed_progress.append(dict(q69_manager.get(job_id)["progress"]))
        detail_cb({"processed": 5, "successful": 5, "failed": 0, "pending": 5, "total": 10})
        observed_progress.append(dict(q69_manager.get(job_id)["progress"]))
        assert logging.getLogger("httpx").level == logging.WARNING
        return 0

    with patch("pipeline.long_video.run_long_video", side_effect=fake_run_long_video):
        q69_manager._run_attempt(job_id, "sk-test-dummy", generation=gen)

    assert len(observed_progress) == 2
    assert observed_progress[0]["successful"] == 4
    assert observed_progress[0]["pending"] == 6
    assert observed_progress[1]["successful"] == 5
    assert observed_progress[1]["pending"] == 5


def test_q69_legacy_progress_callback_still_works_without_detail_callback(
    q69_manager: jobs_module.JobManager, tmp_path: Path,
):
    job = _seed_job(q69_manager, tmp_path, job_id="q69legacy")
    job_id, gen = job["id"], job["generation"]
    observed: list[dict] = []

    def fake_run_long_video(**kwargs):
        kwargs["progress_callback"](3, 8)
        observed.append(dict(q69_manager.get(job_id)["progress"]))
        return 0

    with patch("pipeline.long_video.run_long_video", side_effect=fake_run_long_video):
        q69_manager._run_attempt(job_id, "sk-test-dummy", generation=gen)

    assert observed == [{"completed": 3, "total": 8}]
