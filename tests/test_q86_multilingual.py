"""Regression and adversarial tests for q86 multilingual 4.1 backend fixes."""
from __future__ import annotations

import pytest

from pipeline.candidates import SourceCandidate, build_source_union
from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.parser.srt_parser import Subtitle, ms_to_timestamp as ts
from pipeline.preprocess.dedupe import dedupe_youtube_subs
from pipeline.preprocess.dual_source_glossary import (
    reconcile_cjk_dual_source_glossary,
    reconcile_en_dual_source_glossary,
)
from pipeline.preprocess.korean_overlap import disputed_readings
from pipeline.preprocess.source_arbitration import (
    ArbitratedUnit,
    ArbitrationKnowledge,
    arbitrate_candidates,
    detect_hallucinated_entities,
)
from pipeline.risk_queue import _numbers_equivalent, _semantic_marker_issues, build_risk_queue


def _cue(cid: int, start_ms: int, end_ms: int, text: str) -> Subtitle:
    return Subtitle(cid, ts(start_ms), ts(end_ms), text)


# ------------------------------------------------------------------
# 1. YouTube 2-line rolling caption single-token rollover (dedupe.py)
# ------------------------------------------------------------------

def test_dedupe_strips_ko_single_token_and_stage_rollover_lines():
    raw = [
        _cue(1, 0, 2000, ">> 어? 거꾸로\n질문하다니."),
        _cue(2, 2000, 4000, "질문하다니.\n음."),
        _cue(3, 4000, 6000, "사사일일\n[웃음]"),
        _cue(4, 6000, 8000, "[웃음]\n갑자기 경연처럼"),
    ]
    cleaned = dedupe_youtube_subs(raw, source_language="ko")
    assert [c.text for c in cleaned] == [
        ">> 어? 거꾸로\n질문하다니.",
        "음.",
        "사사일일\n[웃음]",
        "갑자기 경연처럼",
    ]


def test_dedupe_preserves_distinct_multiline_cues_without_rollover():
    raw = [
        _cue(1, 0, 2000, "첫 줄입니다.\n둘째 줄입니다."),
        _cue(2, 2000, 4000, "셋째 줄입니다.\n넷째 줄입니다."),
    ]
    cleaned = dedupe_youtube_subs(raw, source_language="ko")
    assert [c.text for c in cleaned] == [
        "첫 줄입니다.\n둘째 줄입니다.",
        "셋째 줄입니다.\n넷째 줄입니다.",
    ]


# ------------------------------------------------------------------
# 2. Cross-track overlap, sliver ownership, and truncated decimal echo
# ------------------------------------------------------------------

def test_en_overlapping_secondary_prefix_echo_is_absorbed_chronologically():
    primary = [
        _cue(1, 83040, 86360, "Anna already supports both tune conquered and tune rupture,"),
        _cue(2, 86360, 91480, "so if Amethyst ends up on tune conquered and Kaveh lands on tune rupture,"),
    ]
    secondary = [
        _cue(1, 82980, 85900, "Ana already supports both Toon Conquered and Toon Rupture."),
        _cue(2, 86040, 88340, "So if Amethyst ends up on Toon"),
        _cue(3, 88340, 93799, "Concord and Cairne lands on Chun Rupture, Ana would suddenly cover two brand new teams"),
    ]
    cands = build_source_union(primary, secondary, source_language="en")
    assert len(cands) == 2
    assert cands[1].primary_evidence == primary[1].text
    assert cands[1].secondary_evidence.startswith("So if Amethyst ends up on Toon")
    assert "Cairne" in cands[1].secondary_evidence


def test_en_overlapping_secondary_with_different_negation_or_number_not_absorbed():
    primary = [_cue(1, 1000, 6000, "Amethyst has two resonance modes in early leaks.")]
    secondary_neg = [_cue(1, 800, 3200, "Amethyst does not have two resonance modes")]
    secondary_num = [_cue(1, 800, 3200, "Amethyst has three resonance modes")]
    assert len(build_source_union(primary, secondary_neg, source_language="en")) == 2
    assert len(build_source_union(primary, secondary_num, source_language="en")) == 2


def test_ja_ko_secondary_boundary_sliver_not_stolen_by_previous_primary():
    primary = [
        _cue(1, 0, 5000, "そろそろ復刻させてくれって人は意外といるかもしれません。"),
        _cue(2, 5000, 12000, "続いて属性予想ですね。ケアンは説明がかなり水って感じを強調しているので"),
    ]
    secondary = [
        _cue(1, 0, 4800, "そろそろ復刻させてくれって人は意外といるかもしれません。"),
        # Only 220ms overlaps primary[0] (12.6% of secondary[1]); 87.4% belongs to primary[1].
        _cue(2, 4780, 6520, "続いて、属性予想ですね。"),
        _cue(3, 6600, 11800, "ケアンは説明がかなり水って感じを強調しているので"),
    ]
    cands = build_source_union(primary, secondary, source_language="ja")
    assert len(cands) == 2
    assert "属性予想" not in cands[0].secondary_evidence
    assert "属性予想" in cands[1].secondary_evidence


def test_ja_opening_greeting_and_truncated_decimal_echo_absorbed():
    primary = [
        _cue(1, 3690, 12809, "皆さんこんにちは。今回は4.0実装予定キャラが判明したので準備の動画ですね。"),
    ]
    secondary = [
        _cue(1, 0, 820, "みなさんこんにちは。"),
        _cue(2, 1520, 2500, "今回は、4."),
        _cue(3, 2640, 12119, "0実装予定キャラが判明したので、準備の動画ですね。"),
    ]
    cands = build_source_union(primary, secondary, source_language="ja")
    assert len(cands) == 1
    assert cands[0].primary_evidence == primary[0].text
    assert cands[0].offset_fragment is not None


def test_ko_disputed_readings_catches_high_overlap_asr_typo_clause():
    a = SourceCandidate(
        "s", ts(150560), ts(153492),
        secondary_evidence="남 난 괜찮더라 모델님",
        source_language="ko",
        flags=["primary_missing", "union_overlap_clipped"],
        secondary_start=ts(150560), secondary_end=ts(155759),
    )
    b = SourceCandidate(
        "p", ts(153492), ts(158182),
        primary_evidence="그렇긴 하네.\n>> 난 괜찮더라, 모델링.",
        source_language="ko",
        flags=["secondary_missing"],
    )
    assert disputed_readings([a, b]) == {0, 1}


# ------------------------------------------------------------------
# 3. Neighbor spillover guard uses committed prev_emitted (no silent drop)
# ------------------------------------------------------------------

def test_arbitration_prev_spillover_checks_emitted_not_unchosen_secondary(tmp_path):
    # Cue 1 picks primary (without the spilled tail in secondary).
    # Cue 2's primary contains that speech; it must NOT be treated as duplicating cue 1!
    c1 = SourceCandidate(
        "k1", ts(0), ts(5000), source_language="ko",
        primary_evidence="용병단들은 다 마스크 똑같이 쓰고 있잖아. 캐온이는 일단 용병단 쪽에 해당하는 걸로 보이고.",
        secondary_evidence=(
            "용병단들 다 마스크 똑같이 쓰고 있잖아요 케언이는 일단 용병단 쪽에 해당하는 걸로 보이고 "
            "만약에 그 케언도 이미 나왔기 때문에 이 친구랑 같이 픽업을 한다면 그러면 결국 이거야"
        ),
        primary_coverage=1.0, secondary_coverage=0.95,
    )
    c2 = SourceCandidate(
        "k2", ts(5000), ts(12000), source_language="ko",
        primary_evidence=(
            "만약에 그 캐온도 이미 나왔기 때문에 이 친구랑 같이 픽업을 한다면 그러면 결국 이거야. "
            "이 친구와 캐온과 둘 중에 하나 고르라고 이렇게 픽업을 나올 가능성이 높아요."
        ),
        secondary_evidence="이렇게 픽업을 나올 가능성이 높아요",
        primary_coverage=1.0, secondary_coverage=0.68,
    )
    units = arbitrate_candidates([c1, c2], source_language="ko", data_dir=str(tmp_path))
    assert units["k1"].source_decision == "primary"
    # Cue 2 must retain the full dialogue instead of collapsing to the 18%-length secondary tail!
    assert "둘 중에 하나 고르라고" in units["k2"].canonical_source_text


# ------------------------------------------------------------------
# 4. Audited dual-source glossary slot reconciliation (EN + JA/KO)
# ------------------------------------------------------------------

def test_en_dual_source_glossary_recovers_aligned_proper_names_safely():
    entity_terms = {"Cairn": "砂", "Kuro": "库洛", "Hiyuki": "绯雪", "Amethyst": "哀莫西什"}
    all_glossary = frozenset(k.casefold() for k in entity_terms)

    # Interior slot with possessive and [music] tag
    out, ev = reconcile_en_dual_source_glossary(
        "and we just got a fresh leak on Amethyst [music] and Kaveh's attributes and weapons.",
        "and we just got a fresh leak on Amethyst and Cairn's attributes and weapons",
        entity_terms=entity_terms, all_glossary_lower=all_glossary,
    )
    assert "Cairn's" in out and "Kaveh" not in out and len(ev) == 1

    # Cue-end slot where secondary continues into the next sentence
    out2, ev2 = reconcile_en_dual_source_glossary(
        "Glacio Broadblade Amethyst or Aero Gauntlet Karin?",
        "glacial broadblade amethyst or aero gauntlet cairn and would you actually want unison on",
        entity_terms=entity_terms, all_glossary_lower=all_glossary,
    )
    assert out2.endswith("Cairn?") and len(ev2) == 1

    # Safety: never overwrite an ordinary English word or an existing glossary word,
    # and never replace without flanking context anchors.
    unchanged_common, ev_c = reconcile_en_dual_source_glossary(
        "Wait until morning before dark arrives.",
        "Wait until morning before Cairn arrives.",
        entity_terms=entity_terms, all_glossary_lower=all_glossary,
    )
    assert unchanged_common == "Wait until morning before dark arrives." and not ev_c

    unchanged_unanchored, ev_u = reconcile_en_dual_source_glossary(
        "Completely unrelated Kaveh sentence here.",
        "Totally different Cairn words there.",
        entity_terms=entity_terms, all_glossary_lower=all_glossary,
    )
    assert unchanged_unanchored == "Completely unrelated Kaveh sentence here." and not ev_u


def test_cjk_dual_source_glossary_recovers_ko_and_ja_aligned_slots():
    ko_out, ko_terms = reconcile_cjk_dual_source_glossary(
        "캐온은 얼굴에 마스크를 쓰고 있고 캐온이는 일단 용병단 쪽에 해당하는 걸로 보이고.",
        "케언은 얼굴에 마스크를 쓰고 있고 케언이는 일단 용병단 쪽에 해당하는 걸로 보이고",
        source_language="ko",
        entity_terms={"케언"},
        all_known_terms={"케언"},
        stopwords=set(),
    )
    assert ko_terms == ["케언"]
    assert "케언은" in ko_out and "케언이는" in ko_out and "캐온" not in ko_out

    ja_out, ja_terms = reconcile_cjk_dual_source_glossary(
        "で、説明についてはこちら。まずはプロフィール。ネオユニヴァーンのカリウド。",
        "で、説明についてはこちらまずは、プロフィールネオユニオンのカリウド",
        source_language="ja",
        entity_terms={"ネオユニオン"},
        all_known_terms={"ネオユニオン"},
        stopwords=set(),
    )
    assert ja_terms == ["ネオユニオン"]
    assert "ネオユニオンのカリウド" in ja_out


# ------------------------------------------------------------------
# 5. Risk-queue & entity-resolution precision (P1)
# ------------------------------------------------------------------

def test_en_sentence_initial_ordinary_words_and_unlike_prefix():
    for sentence in (
        "Version 4.0 is only two days away.",
        "According to the latest leaks, everything is ready.",
        "Earlier leaks already pointed to her clones.",
    ):
        found = [
            item["surface"]
            for item in resolve_entity_candidates(sentence, {}, source_language="en")
            if item.get("risk") == "unknown_entity"
        ]
        assert found == []

    unlike_found = [
        item["surface"]
        for item in resolve_entity_candidates("Unlike Kaveh, she has two modes.", {}, source_language="en")
        if item.get("risk") == "unknown_entity"
    ]
    assert unlike_found == ["Kaveh"]


def test_en_month_date_range_equivalence_and_wrong_month_detection():
    src = "we should see the next character reveal sometime between December 28th and December 30th."
    assert _numbers_equivalent(src, "那我们大概会在12月28号到30号之间看到下一位角色的揭晓", "en")
    assert not _numbers_equivalent(src, "那我们大概会在11月28号到30号之间看到下一位角色的揭晓", "en")
    assert not _numbers_equivalent(src, "那我们大概会在12月28号到29号之间看到下一位角色的揭晓", "en")


def test_ja_double_negation_idiom_kagon_dewa_nai_and_real_negation():
    assert "negation_missing" not in _semantic_marker_issues(
        "されることは確定と言っても過言ではありません。",
        "可以说是确定的了。",
        "ja",
    )
    # Real second negation in the same sentence must still be caught.
    assert "negation_missing" in _semantic_marker_issues(
        "実装されないと言っても過言ではありません。",
        "可以说是会实装的了。",
        "ja",
    )


def test_grounded_scientific_transliteration_mobius_requires_source_stem():
    knowledge = ArbitrationKnowledge(source_language="ko")
    unit_grounded = ArbitratedUnit(
        "k1", 0, 2000, "ko",
        primary_evidence="와우. 뫼비우스의 띠.",
        canonical_source_text="와우. 뫼비우스의 띠.",
        unknown_entities=["뫼비우스의"],
    )
    assert detect_hallucinated_entities("哇哦。莫比乌斯环。", unit_grounded, knowledge) == []

    unit_ungrounded = ArbitratedUnit(
        "k2", 0, 2000, "ko",
        primary_evidence="와우. 이상한 띠.",
        canonical_source_text="와우. 이상한 띠.",
        unknown_entities=["이상한"],
    )
    assert "莫比乌斯" in detect_hallucinated_entities("哇哦。莫比乌斯环。", unit_ungrounded, knowledge)
