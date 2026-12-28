"""Regression tests for q71 upgrades:
- Known multi-char Chinese glossary terms (e.g. 索拉里斯, 卡提希娅) masked before
  4-char hallucination slicing in ja/ko so cross-boundary substrings like 里斯星球
  never trigger false hallucinated_entity while real hallucinations stay caught
- _merge_arbitration_risks merges into existing RiskItem for the same subtitle_id
  via dataclasses.replace (0 duplicate cue cards across ja/ko)
- Korean contrast/concessive translations using 但/却/而/反而 do not falsely trigger
  condition_marker_missing, while genuine dropped conditionals stay flagged
- Korean ASR corrections normalize 방랑제/방릉자/기엄/크라울리스 and particle-bound
  금이를/금이가/금이는 without touching ordinary Korean "금이 가다"
- English Unicita -> 黎那汐塔 and ordinary words Rivers/Obsessed/Judging
"""
from __future__ import annotations

import json
from pathlib import Path

from pipeline.candidates import SourceCandidate
from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.long_video import _merge_arbitration_risks
from pipeline.parser.srt_parser import Subtitle
from pipeline.preprocess.asr_normalize import load_asr_corrections, normalize_asr_text
from pipeline.preprocess.source_arbitration import (
    ArbitratedUnit,
    ArbitrationKnowledge,
    detect_hallucinated_entities,
)
from pipeline.risk_queue import RiskItem, build_risk_queue


REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = str(REPO_ROOT / "data")


def test_q71_hallucination_detector_masks_known_zh_terms_across_4char_boundaries():
    knowledge = ArbitrationKnowledge(
        source_language="ko",
        known_target_terms={"索拉里斯", "卡提希娅", "漂泊者"},
    )
    unit = ArbitratedUnit(
        key="5",
        start_ms=0,
        end_ms=5000,
        source_language="ko",
        canonical_source_text="솔라리스 행성으로 보냅니다",
        unknown_entities=["우주에서", "신적인"],
    )
    # "然后将其送往索拉里斯星球" used to chop at index 8 into "送往索拉" + "里斯星球"!
    assert detect_hallucinated_entities(
        "在手背上刻下声痕，然后将其送往索拉里斯星球。", unit, knowledge,
    ) == []
    assert detect_hallucinated_entities(
        "这就是卡提希娅的故事。", unit, knowledge,
    ) == []
    # Genuine hallucinations MUST still be caught even alongside known terms!
    assert "梅卡乌特" in detect_hallucinated_entities(
        "送往索拉里斯星球的梅卡乌特很强。", unit, knowledge,
    )


def test_q71_merge_arbitration_risks_deduplicates_existing_cue_card():
    candidates = [
        SourceCandidate(
            key="00:00:00,000|00:00:02,000|1",
            start="00:00:00,000",
            end="00:00:02,000",
            primary_evidence="이번 작동에서 메카우터는",
            secondary_evidence="이번 작동에서 메카우터는",
            primary_source="youtube",
            secondary_source="whisper",
            source_language="ko",
            primary_coverage=1.0,
            secondary_coverage=1.0,
            flags=[],
        )
    ]
    translated = [Subtitle(1, "00:00:00,000", "00:00:02,000", "这次作战中，梅卡乌特")]
    existing = RiskItem(
        key="00:00:00,000|00:00:02,000|1",
        subtitle_id=1,
        start="00:00:00,000",
        end="00:00:02,000",
        score=5,
        reasons=["person_name_present"],
        english="이번 작동에서 메카우터는",
        capcut_en="이번 작동에서 메카우터는",
        whisper_en="이번 작동에서 메카우터는",
        translated="这次作战中，梅卡乌特",
        severity="medium",
        source_language="ko",
        source_text="이번 작동에서 메카우터는",
        primary_evidence="이번 작동에서 메카우터는",
        secondary_evidence="이번 작동에서 메카우터는",
        review_required=True,
    )

    merged = _merge_arbitration_risks([existing], candidates, translated, DATA_DIR, "ko")
    assert len(merged) == 1, merged
    assert merged[0].subtitle_id == 1
    assert merged[0].key == existing.key
    assert "person_name_present" in merged[0].reasons
    assert any(r.startswith("unknown_entity:") for r in merged[0].reasons)
    assert any(r.startswith("hallucinated_entity:") for r in merged[0].reasons)
    # Non-mutating: caller's original RiskItem instance must stay unchanged
    assert existing.reasons == ["person_name_present"]


def test_q71_korean_contrast_markers_do_not_falsely_trigger_condition_missing():
    cases = [
        ("하지만 방랑자의 몸 상태는 좋았고", "但漂泊者的身体状态很好"),
        ("설지와 합류하는데 크라운리스에게 습격을 당합니다", "与白芷会合，却遭到了无冠者的袭击"),
        ("금주라는 것을 알게 되는데 방랑자는 기억을 잃은 상태였죠", "得知这里是今州，而漂泊者处于失忆状态"),
        ("하지만 금희는 부재중이었고 대신 산화를 만나죠", "但今汐不在，反而见到了散华"),
    ]
    cands = [
        SourceCandidate(
            key=f"ko-{i}",
            start=f"00:00:{i*2:02d},000",
            end=f"00:00:{i*2+2:02d},000",
            primary_evidence=src,
            secondary_evidence=src,
            source_language="ko",
            flags=[],
        )
        for i, (src, _) in enumerate(cases, 1)
    ]
    subs = [
        Subtitle(i, cands[i - 1].start, cands[i - 1].end, zh)
        for i, (_, zh) in enumerate(cases, 1)
    ]
    risks = build_risk_queue(cands, subs, source_language="ko")
    assert not any("condition_marker_missing" in r.reasons for r in risks), risks

    # Genuine dropped conditional ("만약 못 가면" translated with zero condition/logic marker) STILL flags!
    bad_cand = [SourceCandidate(
        key="ko-bad",
        start="00:00:00,000",
        end="00:00:02,000",
        primary_evidence="만약 실패하면 끝이야",
        secondary_evidence="만약 실패하면 끝이야",
        source_language="ko",
        flags=[],
    )]
    bad_sub = [Subtitle(1, "00:00:00,000", "00:00:02,000", "失败就完了")]
    bad_risks = build_risk_queue(bad_cand, bad_sub, source_language="ko")
    assert any("condition_marker_missing" in r.reasons for r in bad_risks), bad_risks


def test_q71_korean_asr_corrections_normalize_names_without_hurting_ordinary_words():
    corrections = load_asr_corrections(
        str(REPO_ROOT / "data" / "asr_corrections.json"), source_language="ko",
    )
    fixed_1 = normalize_asr_text("방랑제가 금이를 만나러 갑니다", corrections)
    assert "방랑자가" in fixed_1 and "금희를" in fixed_1
    fixed_2 = normalize_asr_text("방릉자를 두고 기엄을 만나 크라울리스에게 습격", corrections)
    assert "방랑자를" in fixed_2 and "기염을" in fixed_2 and "크라운리스에게" in fixed_2
    # Ordinary Korean "금이 가다" ("a crack forms") must NOT be rewritten to 금희!
    ordinary = normalize_asr_text("벽에 금이 가고 금이 비싸다", corrections)
    assert ordinary == "벽에 금이 가고 금이 비싸다"


def test_q71_english_unicita_and_ordinary_sentence_starters():
    entries = json.loads((REPO_ROOT / "data" / "tricky_terms.json").read_text(encoding="utf-8"))
    by_folded = {e["pattern"].casefold(): e["correct"] for e in entries}
    assert by_folded.get("unicita") == "黎那汐塔"
    assert len(by_folded) == len(entries), "Duplicate pattern in tricky_terms.json"

    for sentence in (
        "Rivers eventually converge into the same ocean.",
        "Obsessed with the crafting of poison.",
        "Judging from the clues, this is real.",
    ):
        cands = resolve_entity_candidates(sentence, {}, source_language="en")
        assert not [c for c in cands if c.get("classification") == "possible_entity"], (sentence, cands)
