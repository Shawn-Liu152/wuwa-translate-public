"""q83 self-optimization regression tests (verified against real WuWa 4.0+ EN/JA/KO videos)."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from pipeline.candidates import SourceCandidate
from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt
from pipeline.preprocess.dedupe import dedupe_youtube_subs
from pipeline.preprocess.glossary import korean_term_matches
from pipeline.preprocess.music import strip_music_annotations
from pipeline.preprocess.source_arbitration import (
    ArbitratedUnit,
    ArbitrationKnowledge,
    _strip_evidence_prefix,
    arbitrate_candidates,
)
from pipeline.preprocess.source_reconstruction import (
    _evaluate_reconstruction_acceptance,
    reconstruct_sources,
)
from pipeline.preprocess.word_segmenter import semantic_units
from pipeline.risk_queue import (
    _numbers_equivalent,
    _semantic_marker_issues,
    build_risk_queue,
)
from pipeline.source_preflight import parse_json3_events
from pipeline.translate.llm import BaseTranslator
from pipeline.translate.semantic_review import semantic_review_signals
from pipeline.translate.term_senses import scoped_term_hints


# ---- 1. P0 JA dedupe leading newline + save_srt framing guard ----

def test_ja_dedupe_strips_leading_newline_and_preserves_roundtrip(tmp_path):
    """Real 4OD7M7uz4V4 regression: rolling JA 2-line captions must not lose cues on save/parse."""
    subs = [
        Subtitle(1, "00:00:00,000", "00:00:02,500", "皆さんこんにちは"),
        Subtitle(2, "00:00:02,500", "00:00:05,000", "皆さんこんにちは\nアメシストが発表されました"),
        Subtitle(3, "00:00:05,000", "00:00:08,000", "アメシストが発表されました\n新联邦のキャラですね"),
    ]
    cleaned = dedupe_youtube_subs(subs, source_language="ja")
    assert len(cleaned) == 3
    assert all(not c.text.startswith("\n") and c.text.strip() for c in cleaned)
    out = tmp_path / "ja_cleaned.srt"
    save_srt(str(out), cleaned)
    reparsed = parse_srt(str(out))
    assert [c.text for c in reparsed] == [
        "皆さんこんにちは",
        "アメシストが発表されました",
        "新联邦のキャラですね",
    ]


def test_save_srt_sanitizes_internal_and_leading_blank_lines(tmp_path):
    out = tmp_path / "safe.srt"
    save_srt(str(out), [
        Subtitle(1, "00:00:00,000", "00:00:02,000", "\nLine A\n\nLine B\n"),
        Subtitle(2, "00:00:02,000", "00:00:04,000", ""),
        Subtitle(3, "00:00:04,000", "00:00:06,000", "Line C"),
    ])
    reparsed = parse_srt(str(out))
    assert len(reparsed) == 3
    assert reparsed[0].text == "Line A\nLine B"
    assert reparsed[1].text == ""
    assert reparsed[2].text == "Line C"


# ---- 2. P0 EN word_segmenter speaker prefixes, bracketed tags & sparse multi-word segments ----

def _make_json3_rows(tmp_path, event_tokens):
    events = []
    clock = 0
    for segs in event_tokens:
        dur = max(320, len(segs) * 320)
        events.append({
            "tStartMs": clock,
            "dDurationMs": dur,
            "segs": [
                {"utf8": (tok if i == 0 else " " + tok), "tOffsetMs": i * 320}
                for i, tok in enumerate(segs)
            ],
        })
        clock += dur
    path = tmp_path / "sample.json3"
    path.write_text(json.dumps({"events": events}), encoding="utf-8")
    return parse_json3_events(path)


def test_word_segmenter_handles_speaker_prefixes_and_bracketed_tags_without_ties(tmp_path):
    rows = _make_json3_rows(tmp_path, [
        [">> Lady", "Anis,", "your", "generosity", "is", "well"],
        ["received.", ">> This", "is", "the", "last", "chip"],
        ["you", "have.", ">> [groaning and screaming]", "[\xa0__\xa0]", "what", "a"],
        ["twist", "going to", "happen", "next", "time", "around."],
    ])
    units = semantic_units({"events": rows})
    assert units, "Non-tied track with >> prefixes, [tags], and sparse 'going to' must enter word-v1"
    texts = [u["text"] for u in units]
    assert any(t.startswith(">> Lady") for t in texts)
    assert any(t.startswith(">> This") for t in texts)
    assert any(t.startswith(">> [groaning and screaming]") for t in texts)
    # Speaker boundary must never merge across >>
    assert all(">>" not in t[2:] for t in texts)


def test_word_segmenter_still_rejects_coarse_multiword_track(tmp_path):
    rows = _make_json3_rows(tmp_path, [
        ["We went to"],
        ["the old city"],
        ["and found a"],
        ["hidden secret map."],
    ])
    assert semantic_units({"events": rows}) == []


# ---- 3. P0 Source reconstruction: preflight, max_tokens=1024, parallel & spaced decimals ----

def test_reconstruct_sources_calls_preflight_uses_1024_and_runs_parallel(tmp_path):
    class ParallelMockTranslator:
        _provider_coordinator = object()

        def __init__(self):
            self.preflight_calls = 0
            self.max_tokens_seen = []
            self.active = 0
            self.peak_active = 0
            self._lock = threading.Lock()

        def preflight_check(self):
            self.preflight_calls += 1

        def _request_api(self, prompt: str, **kwargs):
            with self._lock:
                self.max_tokens_seen.append(kwargs.get("max_tokens"))
                self.active += 1
                self.peak_active = max(self.peak_active, self.active)
            time.sleep(0.05)
            with self._lock:
                self.active -= 1
            return "バージョン4.0は火曜日始まりです", 50, 20

    units = {}
    for i in range(1, 5):
        key = f"00:00:0{i},000|00:00:0{i+1},000|{i}"
        units[key] = ArbitratedUnit(
            key=key, start_ms=i * 1000, end_ms=(i + 1) * 1000,
            source_language="ja",
            primary_evidence="バージョン4. 0は火曜日始まりです",
            secondary_evidence="バージョン4.0は火曜日始まりです",
            canonical_source_text="バージョン4. 0は火曜日始まりです",
            source_decision="unresolved",
            source_confidence=0.3,
            source_conflict=True,
        )
    translator = ParallelMockTranslator()
    trace = str(tmp_path / "trace.json")
    results = reconstruct_sources(
        units, [], source_language="ja", translator=translator,
        trace_path=trace, max_workers=4,
    )
    assert translator.preflight_calls == 1
    assert all(mt == 1024 for mt in translator.max_tokens_seen)
    assert translator.peak_active >= 2
    assert len(results) == 4
    assert all(r["acceptance"] == "accepted" for r in results.values())


def test_reconstruction_acceptance_allows_spaced_decimal_repair():
    unit = ArbitratedUnit(
        key="1", start_ms=0, end_ms=3000, source_language="ja",
        primary_evidence="今回バージョン4. 0は火曜日始まりです",
        secondary_evidence="今回バージョン4. 0は火曜日始まりです",
        canonical_source_text="今回バージョン4. 0は火曜日始まりです",
        source_decision="unresolved", source_confidence=0.3, source_conflict=True,
    )
    knowledge = ArbitrationKnowledge(source_language="ja")
    acc, reasons = _evaluate_reconstruction_acceptance(
        unit, "今回バージョン4.0は火曜日始まりです", knowledge, [], [],
    )
    assert acc == "accepted", (acc, reasons)


# ---- 4. P0 JA/KO neighbor-spillover guard & multi-line >> strip ----

def test_strip_evidence_prefix_handles_multiline_speaker_markers():
    assert _strip_evidence_prefix(">> 안녕하세요") == "안녕하세요"
    assert _strip_evidence_prefix("안나.\n>> 손가락에 성원이.") == "안나.\n손가락에 성원이."
    assert _strip_evidence_prefix("아니. >> 정말 많이 컸구나") == "아니. 정말 많이 컸구나"


def test_arbitrate_blocks_whisper_neighbor_spillover_duplicate():
    """Real ja_goro #15/#16 regression: Whisper glued #16 onto #15 with typos."""
    c1 = SourceCandidate(
        key="00:01:22,749|00:01:32,425|15",
        start="00:01:22,749", end="00:01:32,425",
        source_language="ja",
        primary_evidence="最近のこのタイプの立ち絵はアンナならこのようにネオユニオンの所属ロゴが最初から付いていました",
        secondary_evidence=(
            "最近のこのタイプの立ち絵っていうのはアンナならこういうようにネオニオンの所属ロゴが最初からついてました"
            "ところがアメシストには所属ロゴが一切なくて名前の左側に赤いノイズのような波形だけが入っています"
        ),
        primary_coverage=0.8, secondary_coverage=1.0,
    )
    c2 = SourceCandidate(
        key="00:01:32,425|00:01:39,632|16",
        start="00:01:32,425", end="00:01:39,632",
        source_language="ja",
        primary_evidence="ところがアメシストには所属ロゴが一切なくて名前の左側に赤いノイズのような波形だけが入っています",
        secondary_evidence="",
        primary_coverage=1.0, secondary_coverage=0.0,
    )
    units = arbitrate_candidates([c1, c2], source_language="ja")
    u1 = units[c1.key]
    assert u1.source_decision == "primary"
    assert "ネオユニオン" in u1.canonical_source_text
    assert "赤いノイズ" not in u1.canonical_source_text
    assert any(r.startswith("neighbor_spillover_guard:") for r in u1.reasons)


def test_ja_stopwords_ignore_everyday_katakana_loanwords():
    c = SourceCandidate(
        key="00:00:00,000|00:00:05,000|1",
        start="00:00:00,000", end="00:00:05,000",
        source_language="ja",
        primary_evidence="バージョン4.1のキャラクターのプロフィールとストーリーとバフを解説しますザルガロンとアメシスト",
        secondary_evidence="",
    )
    units = arbitrate_candidates([c], source_language="ja")
    unknowns = units[c.key].unknown_entities
    for common in ("バージョン", "キャラクター", "プロフィール", "ストーリー", "バフ"):
        assert common not in unknowns
    # アメシスト is now an official 4.1 glossary term, while unseen katakana stays flagged.
    assert "アメシスト" not in unknowns
    assert "ザルガロン" in unknowns


# ---- 5. P0 KO particle-aware term boundary ----

def test_korean_term_matches_blocks_prefix_hijack_but_allows_particles():
    assert not korean_term_matches("한 곡만 더 불어줄래, 루시엘?", "루시")
    assert not korean_term_matches("루시엘한테 쓰는 편지", "루시")
    assert not korean_term_matches("정말 많이 컸구나, 루시안.", "루시")
    assert not korean_term_matches("메카스카", "스카")
    assert korean_term_matches("루시는 정말 강해", "루시")
    assert korean_term_matches("루시한테 물어봐", "루시")
    assert korean_term_matches("루시!", "루시")
    assert korean_term_matches("스카가 나타났다", "스카")
    assert korean_term_matches("나 방랑자긴 한데", "방랑자")


# ---- 6. P0 LLM parse strips leaked >> speaker markers ----

def test_llm_parse_response_strips_leaked_speaker_markers():
    class DummyTranslator(BaseTranslator):
        @property
        def default_model(self):
            return "dummy"

        @property
        def name(self):
            return "dummy"

        def _call_api(self, prompt: str):
            return "", 0, 0

    translator = DummyTranslator(api_key="test")
    batch = [
        Subtitle(1, "00:00:00,000", "00:00:02,000", ">> Lady Anis, welcome."),
        Subtitle(2, "00:00:02,000", "00:00:04,000", "아니.\n>> 정말 많이 컸구나."),
        Subtitle(3, "00:00:04,000", "00:00:06,000", "Normal line"),
    ]
    response = "[1] >> Anis 女士，欢迎。\n[2] 不是。>> 真的长大了不少啊。\n[3] 普通台词"
    parsed = translator._parse_response(response, batch)
    assert parsed[0].translated == "Anis 女士，欢迎。"
    assert parsed[1].translated == "不是。真的长大了不少啊。"
    assert parsed[2].translated == "普通台词"


# ---- 7. P1 risk_queue & semantic_review false positive fixes + counterexamples ----

def test_numbers_equivalent_scale_spaced_decimal_and_mixed_numerals():
    assert _numbers_equivalent("100 million.", "1亿", "en")
    assert _numbers_equivalent("I'll push the ante to 500 million black gold.", "我把赌注加到5亿黑金", "en")
    assert _numbers_equivalent("1.5 billion", "15亿", "en")
    assert _numbers_equivalent("バージョン4. 0は火曜日", "Ver.4.0是周二", "ja")
    assert _numbers_equivalent("星5が2キャラ...12月31日に2人", "两个五星...12月31日两人", "ja")
    # Counterexamples must STILL fail equivalence!
    assert not _numbers_equivalent("100 million.", "10亿", "en")
    assert not _numbers_equivalent("500 million.", "500万", "en")
    assert not _numbers_equivalent("星5が2キャラ...12月31日", "三个五星...12月31日", "ja")
    assert not _numbers_equivalent("300", "30", "en")


def test_semantic_marker_issues_exempts_ja_maybe_ko_rhetorical_en_oh_no_safely():
    # JA かもしれません (maybe) is NOT negation, but 来ないかもしれません STILL is!
    assert "negation_missing" not in _semantic_marker_issues(
        "秘密に関わっているかもしれません", "可能牵扯到秘密", "ja",
    )
    assert "negation_missing" in _semantic_marker_issues(
        "来ないかもしれません", "可能会来", "ja",
    )
    # KO rhetorical -지 않냐? / -지 않아? with Chinese 吧？, but real 안 STILL checked!
    assert "negation_missing" not in _semantic_marker_issues(
        "야 좀 심하지 않냐?", "喂，这也太过分了吧？", "ko",
    )
    assert "negation_missing" in _semantic_marker_issues(
        "안 가도 되지 않아?", "去了也可以吧？", "ko",
    )
    # EN "Oh, no." distress exclamation, but real "don't" STILL checked!
    assert "negation_missing" not in _semantic_marker_issues(
        ">> Oh, boy. Oh, no.", "哦，天哪，完了", "en",
    )
    assert "negation_missing" in _semantic_marker_issues(
        "Oh, no, I don't want to go.", "完了，我想去", "en",
    )
    assert "negation_missing" in _semantic_marker_issues(
        "Oh, no.", "好耶", "en",
    )


def test_semantic_review_rhetorical_question_and_uncertainty_hints():
    sigs_q = semantic_review_signals(
        "Life is short. Why not wager something that hurts?",
        "人生苦短，何不下点会疼的注",
        "en",
    )
    assert all(s["reason"] != "question_mood_dropped" for s in sigs_q)
    sigs_u = semantic_review_signals(
        "because I've got no idea what else she's supposed to be.",
        "因为我实在想不出她还能是什么。",
        "en",
    )
    assert all(s["reason"] != "epistemic_hedge_dropped" for s in sigs_u)


def test_missing_apostrophe_rovers_grounds_rover_character():
    cand = SourceCandidate(
        key="00:00:01,000|00:00:05,000|1",
        start="00:00:01,000", end="00:00:05,000",
        source_language="en",
        primary_evidence="Whose side is she on? Rovers probably, right?",
    )
    zh = Subtitle(1, "00:00:01,000", "00:00:05,000", "她站哪边？大概是漂泊者那边吧？")
    items = build_risk_queue(
        [cand], [zh],
        glossary={"Rover": "漂泊者"},
        person_glossary={"Rover": "漂泊者"},
        source_language="en",
    )
    assert items
    assert "ungrounded_character_added" not in items[0].reasons


# ---- 8. P1 entity_resolution, term_senses Ultimate, music SFX, whisper default model ----

def test_entity_resolution_article_optional_and_aux_stripping():
    glossary = {"The Shorekeeper": "守岸人", "The Black Shores": "黑海岸"}
    res = resolve_entity_candidates(
        "Shorekeeper initially showed up near Black Shores. Did Hiuki win? Clever girl. Somebody based.",
        glossary, source_language="en",
    )
    known = {e["surface"] for e in res if e["classification"] == "known_entity"}
    unknown = {e["surface"] for e in res if e["classification"] == "possible_entity"}
    assert "Shorekeeper" in known
    assert "Black Shores" in known
    assert "Hiuki" in unknown
    assert "Did Hiuki" not in unknown
    for common in ("Clever", "Somebody", "Based"):
        assert common not in unknown


def test_term_senses_ultimate_scoped_for_ordinary_adjectives():
    from pipeline.translate.term_senses import unscoped_game_terms

    g = {"Ultimate": "大招", "Resonator": "共鸣者"}
    assert "Ultimate" not in unscoped_game_terms(g, "en")
    assert unscoped_game_terms(g, "en").get("Resonator") == "共鸣者"
    assert "Ultimate" not in scoped_term_hints("She has like the Ultimate bluff.", g, "en")
    assert "Ultimate" not in scoped_term_hints("The ultimate goal is survival.", g, "en")
    assert scoped_term_hints("Her ultimate is insane!", g, "en").get("Ultimate") == "大招"
    assert scoped_term_hints("Use her ultimate animation now.", g, "en").get("Ultimate") == "大招"
    assert scoped_term_hints("Pop her ultimate right away.", g, "en").get("Ultimate") == "大招"


def test_music_strips_wrapped_sfx_but_keeps_bare_dialogue():
    assert strip_music_annotations("whole like [snorts]transparent leg") == "whole like transparent leg"
    assert strip_music_annotations(">> [groaning and screaming]") == ""
    assert strip_music_annotations("와.\n[숨을 헐떡임][헉 소리]") == "와."
    # Bare spoken dialogue must NOT be stripped!
    assert strip_music_annotations("Screaming!") == "Screaming!"
    assert strip_music_annotations("Cheering.") == "Cheering."


def test_whisper_transcribe_cli_defaults_non_english_to_turbo(monkeypatch):
    from pipeline.tools import whisper_transcribe as wt

    captured = {}

    def fake_extract(path):
        return path

    def fake_recognize(args, audio_path, windows, model=None):
        captured["model"] = args.model
        captured["language"] = args.language

    monkeypatch.setattr(wt, "extract_audio", fake_extract)
    monkeypatch.setattr(wt, "_recognize", fake_recognize)
    monkeypatch.setattr(wt, "_portable_vad_installed", lambda: False)
    monkeypatch.setattr("sys.argv", ["whisper_transcribe.py", "in.wav", "--language", "ja"])
    wt.main()
    assert captured == {"model": "turbo", "language": "ja"}

    monkeypatch.setattr("sys.argv", ["whisper_transcribe.py", "in.wav", "--language", "en"])
    wt.main()
    assert captured == {"model": "distil-large-v3", "language": "en"}
