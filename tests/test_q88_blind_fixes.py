"""Regression tests for q88 blind-test multilingual fixes (EN/JA/KO + burner)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from pipeline.candidates import build_source_union
from pipeline.display_cues import _split_text, render_final_subtitles
from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.parser.srt_parser import Subtitle
from pipeline.preprocess.asr_normalize import normalize_asr_text
from pipeline.preprocess.dual_source_glossary import reconcile_en_dual_source_glossary
from pipeline.preprocess.glossary import GlossaryDB
from pipeline.preprocess.source_arbitration import (
    ArbitratedUnit,
    ArbitrationKnowledge,
    arbitrate_candidates,
    detect_hallucinated_entities,
)
from pipeline.risk_queue import (
    _ja_kanji_track_disagreement,
    _numbers_equivalent,
    _semantic_marker_issues,
    build_risk_queue,
)
from pipeline.subtitle_burner import BurnRequest, style_for_resolution, write_ass
from pipeline.translate.semantic_review import semantic_review_signals
from pipeline.translate.term_senses import scoped_term_hints


def _cue(cid: int, start_ms: int, end_ms: int, text: str) -> Subtitle:
    def fmt(ms: int) -> str:
        h, r = divmod(ms, 3_600_000)
        m, r = divmod(r, 60_000)
        s, ms_rem = divmod(r, 1_000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms_rem:03d}"
    return Subtitle(cid, fmt(start_ms), fmt(end_ms), text)


def test_en_straddling_secondary_absorbed_without_duplicate_orphan():
    """Secondary straddling two adjacent primaries must not emit a duplicate capcut_missing cue."""
    primary = [
        _cue(1, 7860, 14140, "We now have a solid look at the drip marketing window, estimated reruns,"),
        _cue(2, 14140, 20000, "Fusion Rover, rumored character outfits, and where the map goes next."),
    ]
    secondary = [
        _cue(1, 7860, 13039, "We now have a solid look at the drip marketing window, estimated"),
        _cue(2, 13039, 16359, "reruns, Fusion Rover, rumored character outfits,"),
        _cue(3, 16359, 20000, "and where the map goes next."),
    ]
    union = build_source_union(primary, secondary, source_language="en")
    assert len(union) == 2
    assert not any("capcut_missing" in (c.flags or ()) for c in union)


def test_en_number_word_vs_digit_secondary_absorbed_and_evidence_attached():
    """'Phase 2 alongside Cairne' overlapping 'phase two alongside Karen' attaches evidence without dup."""
    primary = [
        _cue(1, 155392, 162272, "Over in phase two [music] alongside Karen, the longest waiting veterans are Augusta and Siacona,"),
    ]
    secondary = [
        _cue(1, 155020, 157460, "Over in Phase 2 alongside Cairne,"),
        _cue(2, 157460, 162272, "the longest waiting veterans are Augusta"),
    ]
    union = build_source_union(primary, secondary, source_language="en")
    assert len(union) == 1
    assert "Cairne" in union[0].secondary_evidence


def test_en_straddling_secondary_preserves_distinct_negation_or_number():
    """Adversarial: straddling secondary with a genuinely different number/negation must not vanish."""
    primary = [
        _cue(1, 1000, 5000, "Version 4.1 drops two banners in early February,"),
        _cue(2, 5000, 9000, "and keeps the rerun slot open."),
    ]
    secondary = [
        _cue(1, 3800, 6500, "three banners in early February and never keeps the rerun slot open."),
    ]
    union = build_source_union(primary, secondary, source_language="en")
    assert len(union) == 3


def test_en_dual_source_recovers_capitalized_karen_multi_name_run_and_prev_neighbor():
    entity_terms = {
        "Cairn": "砂",
        "Mornye": "莫宁",
        "Qingxiao": "清宵",
        "Aero": "气动",
        "Rover": "漂泊者",
    }
    all_lower = frozenset(k.casefold() for k in entity_terms)

    # 1. Capitalized Karen -> Cairn (even though 'karen' is in _EN_COMMON_WORDS)
    repaired, ev = reconcile_en_dual_source_glossary(
        "leaks for version 4.1 are already moving way past Amethyst and Karen.",
        "leaks for version 4.1 are already moving way past Amethyst and Cairn",
        entity_terms=entity_terms,
        all_glossary_lower=all_lower,
    )
    assert "Cairn" in repaired and "Karen" not in repaired and ev

    # 2. Multi-token 1-to-1 name run (Morne, Chingshao -> Mornye, Qingxiao)
    repaired2, ev2 = reconcile_en_dual_source_glossary(
        "Aemith, Morne, Chingshao, and Denia are live right now,",
        "Emyth, Mornye, Qingxiao, and Denia are live right now,",
        entity_terms=entity_terms,
        all_glossary_lower=all_lower,
    )
    assert "Mornye" in repaired2 and "Qingxiao" in repaired2 and len(ev2) == 2

    # 3. Neighbor secondary tail recovers cross-boundary Karen -> Cairn
    repaired3, ev3 = reconcile_en_dual_source_glossary(
        "and Karen should start surfacing 9 days before the banner goes live,",
        "surfacing nine days before the banner goes live,",
        entity_terms=entity_terms,
        all_glossary_lower=all_lower,
        neighbor_secondary_text="That means early beta kits and real numbers for Amethyst and Cairn should start",
    )
    assert "Cairn" in repaired3 and "Karen" not in repaired3 and ev3

    # 4. Closed-class function word "Over" must NEVER become "Rover"
    unchanged, ev4 = reconcile_en_dual_source_glossary(
        "Over in Phase 2 alongside Cairn",
        "Rover in Phase 2 alongside Cairn",
        entity_terms=entity_terms,
        all_glossary_lower=all_lower,
    )
    assert unchanged.startswith("Over ") and not ev4


def test_en_arrow_combat_slot_only_and_window_combat_gating():
    assert normalize_asr_text("Arrow Echo skill and Arrow Tune Rupture", {}) == "Aero Echo skill and Aero Tune Rupture"
    # General English "arrow" must stay untouched
    assert normalize_asr_text("She fired a golden arrow across the sky.", {}) == "She fired a golden arrow across the sky."

    g = {"Window": "输出窗口期"}
    assert "Window" not in scoped_term_hints("the drip marketing window and beta timeline", g, "en")
    assert "Window" not in scoped_term_hints("tied to the February and Valentine's window", g, "en")
    assert scoped_term_hints("during the burst damage window of the rotation", g, "en").get("Window") == "输出窗口期"


def test_fuzzy_character_matcher_never_maps_over_to_rover(tmp_path):
    db_path = tmp_path / "glossary.db"
    db = GlossaryDB(str(db_path))
    db.insert("Rover", "漂泊者", game="wuwa", category="character", source_language="en")
    matched = db.extract_from_text("Over in Phase 2 alongside Cairn", game="wuwa", source_language="en")
    assert "Over" not in matched and "Rover" not in matched


def test_ja_long_secondary_spilling_into_next_primary_does_not_duplicate():
    from pipeline.candidates import SourceCandidate

    c1 = SourceCandidate(
        key="00:04:23,374|00:04:26,594|36",
        start="00:04:23,374", end="00:04:26,594",
        source_language="ja",
        primary_evidence="次はアメシストの性能予想に関して。",
        secondary_evidence=(
            "次はアメシストの性能予想に関して現状の環境を加味しながら完全にサブチ個人的な憶測ではありますが紹介させていただきます"
        ),
        primary_coverage=1.0, secondary_coverage=1.0,
    )
    c2 = SourceCandidate(
        key="00:04:26,594|00:04:37,694|37",
        start="00:04:26,594", end="00:04:37,694",
        source_language="ja",
        primary_evidence="現状の環境を加味しながら完全にサブチ個人的な憶測ではありますが、紹介させていただきます。個人的には凝縮属性のアタッカーだと予想しています。",
        secondary_evidence="",
        primary_coverage=1.0, secondary_coverage=0.0,
    )
    units = arbitrate_candidates([c1, c2], source_language="ja")
    assert units[c1.key].source_decision == "primary"
    assert "憶測" not in units[c1.key].canonical_source_text
    assert units[c1.key].source_conflict is True


def test_ja_kanji_track_disagreement_catches_homophones_and_ignores_benign_kana():
    assert _ja_kanji_track_disagreement(
        "脅迫者や祭司のように別の世界から来た可能性",
        "漂白者や祭司のように別の世界から来た可能性",
    ) == [("脅迫", "漂白")]
    assert _ja_kanji_track_disagreement(
        "今後も原神の動画をたくさん投稿します",
        "今後名刺の動画をたくさん投稿します",
    )
    assert _ja_kanji_track_disagreement(
        "無修終盤に関しては新サメで大きくインフレ",
        "無収終盤に関しては審査名で大きくインフレ",
    )
    # Benign hiragana <-> kanji spelling variation must NOT trigger
    assert _ja_kanji_track_disagreement(
        "キャラクターに繋げて考察するのは難しい",
        "キャラクターにつなげて考察をするのは難しい",
    ) == []
    assert _ja_kanji_track_disagreement(
        "プロフィールは以下のようになっています",
        "プロフィールはいかのようになっています",
    ) == []


def test_multilingual_risk_false_positive_calibration_keeps_real_defects():
    # JA: かもしれない (contains もし), 是非 (contains 非), じゃないかな, といえば, 普段なら, ありましたら
    assert _semantic_marker_issues(
        "ストーリーに関係があるかもしれませんね。", "可能跟剧情有关", "ja",
    ) == set()
    assert _semantic_marker_issues(
        "是非チャンネル登録と高評価よろしくお願いします。", "请务必订阅频道和点赞", "ja",
    ) == set()
    assert _semantic_marker_issues(
        "やはりループといったところはテーマなんじゃないかなという風に考えます。", "所以我觉得循环应该就是主题吧", "ja",
    ) == set()
    assert _semantic_marker_issues(
        "キャラクターといえばカルテジアを思い出します。", "说到角色会想到卡提希娅", "ja",
    ) == set()
    assert _semantic_marker_issues(
        "普段なら所属のアイコンが書かれる部分です。", "平时写所属图标的地方", "ja",
    ) == set()
    assert _semantic_marker_issues(
        "質問等ありましたら是非コメントまでお願いします。", "有什么问题欢迎到评论区留言", "ja",
    ) == set()
    # Adversarial: REAL negation alongside じゃないかな must STILL be caught
    assert "negation_missing" in _semantic_marker_issues(
        "通常攻撃を使わないんじゃないかなと思います。", "我觉得应该会用普通攻击吧", "ja",
    )

    # EN: does not launch until, not far behind, bare prep month, 只有在
    assert _semantic_marker_issues(
        "Phase 2 does not launch until January 14th.", "第二阶段要到1月14号才上线", "en",
    ) == set()
    assert _semantic_marker_issues(
        "with Lupa and Galbrena not far behind from 3.1.", "露帕和嘉贝莉娜紧随其后，是3.1的", "en",
    ) == set()
    assert _semantic_marker_issues(
        "only really enter the picture if Kuro drops a rerun.", "只有在库洛推出复刻时才会进入考虑", "en",
    ) == set()
    assert _numbers_equivalent("since his 3.5 rerun back in July.", "自从7月3.5版本复刻之后", "en")
    assert not _numbers_equivalent("since his 3.5 rerun back in July.", "自从8月3.5版本复刻之后", "en")

    # KO: 에 따르면 stays advisory-only (never blocks review_required), 워더링 웨이브 -> 《鸣潮》, 20% 할인 <-> 打8折
    from pipeline.candidates import SourceCandidate
    ko_cand = SourceCandidate(
        key="ko-2", start="00:00:06,159", end="00:00:17,690", source_language="ko",
        primary_evidence="초기 정보에 따르면 두 가지 형태를 갖춘 워더링 웨이브의 메인 딜러입니다.",
        canonical_source_text="초기 정보에 따르면 두 가지 형태를 갖춘 워더링 웨이브의 메인 딜러입니다.",
    )
    ko_risks = build_risk_queue(
        [ko_cand],
        [Subtitle(1, "00:00:06,159", "00:00:17,690", "根据早期信息，她是《鸣潮》里拥有两种形态的主C。")],
        source_language="ko",
    )
    assert all(not item.review_required for item in ko_risks)
    assert semantic_review_signals(
        "워더링 웨이브에서 야심 찬 메인 딜러입니다.", "在《鸣潮》里是一位很有野心的主C。", "ko",
    ) == []
    assert _numbers_equivalent("지금 20% 할인하고 있습니다.", "现在打8折。", "ko")
    assert _numbers_equivalent("지금 20% 할인하고 있습니다.", "现在打八折。", "ko")
    assert not _numbers_equivalent("지금 20% 할인하고 있습니다.", "现在打7折。", "ko")


def test_ko_amethyst_context_gating_and_read_only_supplements(tmp_path):
    db_path = tmp_path / "glossary.db"
    db = GlossaryDB(str(db_path))
    db.insert("에머시스트", "哀莫西什", game="wuwa", category="character", source_language="ko")
    (tmp_path / "term_supplements.json").write_text(
        json.dumps({"wuwa": {"ko": {"아메시스트": "哀莫西什"}, "ja": {"凝縮": "冷凝"}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    before_bytes = db_path.read_bytes()
    ext_ko = db.extract_from_text("아메시스트는 오성 응결 대검 캐릭터입니다.", game="wuwa", source_language="ko")
    ext_ja = db.extract_from_text("個人的には凝縮属性のアタッカーです。", game="wuwa", source_language="ja")
    assert ext_ko.get("아메시스트") == "哀莫西什"
    assert ext_ja.get("凝縮") == "冷凝"
    # glossary.db on disk MUST remain byte-identical!
    assert db_path.read_bytes() == before_bytes
    # Gemstone-only context must NOT force character name
    assert "아메시스트" not in scoped_term_hints(
        "아메시스트는 2월의 탄생석 보석으로 자수정이라 불립니다.", ext_ko, "ko",
    )
    assert scoped_term_hints(
        "아메시스트는 조화 유지에 특화된 오성 응결 대검 캐릭터입니다.", ext_ko, "ko",
    ).get("아메시스트") == "哀莫西什"


def test_en_sentence_initial_ordinary_words_not_unknown_entities():
    for sent, word in [
        ("Following the standard 42-day cycle, the livestream lands soon.", "Following"),
        ("Next up are the version 4.1 reruns.", "Next"),
        ("Subscribe so you do not miss the breakdown.", "Subscribe"),
        ("Alongside the story update, leaks point to two outfits.", "Alongside"),
        ("Out of the current roster, who makes sense?", "Out"),
    ]:
        found = [c["surface"] for c in resolve_entity_candidates(sent, {}, source_language="en")]
        assert word not in found


def test_display_split_protects_version_x_and_latin_names():
    pieces = _split_text("第二阶段和砂一起，3.x早期等得最久的两位老角色是奥古斯塔和Chuyuan还有秧秧", 3)
    joined = "".join(pieces)
    assert "3.x" in joined
    assert any("3.x" in p for p in pieces)
    assert any("Chuyuan" in p for p in pieces)


def test_subtitle_burner_box_backdrop_and_default_outline_compat(tmp_path):
    srt = tmp_path / "sample.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\n测试字幕\n", encoding="utf-8")
    out_outline = tmp_path / "outline.ass"
    out_box = tmp_path / "box.ass"
    write_ass(srt, out_outline, style_for_resolution(1920, 1080, font_name="Microsoft YaHei"))
    write_ass(srt, out_box, style_for_resolution(1920, 1080, font_name="Microsoft YaHei", backdrop="box"))
    assert ",1,4.3,0.0,2," in out_outline.read_text(encoding="utf-8")
    assert ",&H22000000,&H22000000,-1,0,0,0,100,100,0,0,3," in out_box.read_text(encoding="utf-8")
    req = BurnRequest(tmp_path / "v.mp4", srt, tmp_path / "o.mp4", subtitle_backdrop="auto")
    assert req.subtitle_backdrop == "auto"
