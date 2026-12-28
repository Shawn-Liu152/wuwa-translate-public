"""Regression tests for q70 upgrades:
- Negative contraction stems (Won't / Didn't / Couldn't) no longer emit bogus unknown_entity
- Regular plural of verified glossary terms (Sentinels / Tacet Discords) resolves as known_entity
- Leading closed-class function words stripped from multi-word Title Case runs (Could Imperator -> Imperator)
- Missing basic closed-class words (For/With/Some/While/Very) no longer flag unknown_entity
- split_risk_reasons merges repeated reason prefixes instead of silently overwriting earlier surfaces
- semantic_review grounds 'Weathering Race' as 《鸣潮》
- All 27 new WuWa 2.2 official terms & ASR variants exist in data/tricky_terms.json without duplicates
"""
from __future__ import annotations

import json
from pathlib import Path

from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.risk_queue import split_risk_reasons, triage_risk_item
from pipeline.translate.semantic_review import semantic_review_signals


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_q70_negative_contractions_not_flagged_but_possessives_preserved():
    for text in (
        "Won't you have a seat?",
        "Didn't the team arrive yet?",
        "Couldn't we try again?",
        "Shouldn't this work?",
        "Isn't that strange?",
        "Wasn't it obvious?",
        "Hasn't started yet.",
    ):
        cands = resolve_entity_candidates(text, {}, source_language="en")
        assert not [c for c in cands if c.get("classification") == "possible_entity"], (text, cands)

    # Possessives of real entities must still be discovered!
    poss = resolve_entity_candidates("Imperator's voice guided me.", {}, source_language="en")
    assert any(c["surface"] == "Imperator" for c in poss), poss


def test_q70_plural_of_verified_glossary_terms_resolves_as_known_entity():
    glossary = {"Sentinel": "岁主", "Tacet Discord": "残象", "Resonator": "共鸣者"}
    cands = resolve_entity_candidates(
        "Didn't the Sentinels and Resonators fight the Tacet Discords?",
        glossary,
        source_language="en",
    )
    by_surface = {c["surface"]: c for c in cands}
    assert by_surface["Sentinels"]["classification"] == "known_entity"
    assert by_surface["Sentinels"]["official_target"] == "岁主"
    assert by_surface["Resonators"]["classification"] == "known_entity"
    assert by_surface["Resonators"]["official_target"] == "共鸣者"
    assert by_surface["Tacet Discords"]["classification"] == "known_entity"
    assert by_surface["Tacet Discords"]["official_target"] == "残象"
    assert not [c for c in cands if c.get("classification") == "possible_entity"], cands


def test_q70_leading_closed_class_word_stripped_exposing_real_entity():
    cands = resolve_entity_candidates(
        "Could Imperator be trying to restore their power?",
        {},
        source_language="en",
    )
    surfaces = [c["surface"] for c in cands if c.get("classification") == "possible_entity"]
    assert surfaces == ["Imperator"], cands

    # Real multi-word proper names and hyphenated names stay intact
    multi = resolve_entity_candidates(
        "Primus Fenrico met Miss Amara near Egla Town.",
        {},
        source_language="en",
    )
    multi_surfaces = [c["surface"] for c in multi if c.get("classification") == "possible_entity"]
    assert "Primus Fenrico" in multi_surfaces
    assert "Miss Amara" in multi_surfaces
    assert "Egla Town" in multi_surfaces


def test_q70_closed_class_words_filtered_while_lore_titles_stay_guarded():
    for sentence in (
        "For centuries.",
        "With it, they can survive.",
        "Some emotions there.",
        "While overclocked, of course.",
        "Very well.",
        "Hmph.",
        "Care to elaborate?",
        "Surprise, surprise, it worked.",
    ):
        cands = resolve_entity_candidates(sentence, {}, source_language="en")
        assert not [c for c in cands if c.get("classification") == "possible_entity"], (sentence, cands)

    # Lore-relevant capitalized titles/factions must NOT be silently suppressed
    for lore_sentence, expected in (
        ("This belongs to the Order.", "Order"),
        ("Outside, they call me the Bane.", "Bane"),
        ("What you see in the Sanctuary is true.", "Sanctuary"),
    ):
        cands = resolve_entity_candidates(lore_sentence, {}, source_language="en")
        assert any(c["surface"] == expected for c in cands), (lore_sentence, cands)


def test_q70_split_risk_reasons_preserves_all_merged_surfaces():
    kinds, surfaces = split_risk_reasons([
        "unknown_entity:MysteryPerson",
        "unknown_entity:Twitch",
    ])
    assert kinds == {"unknown_entity"}
    assert surfaces["unknown_entity"] == ["MysteryPerson", "Twitch"]

    # Triage MUST NOT auto-resolve when an earlier surface is NOT whitelisted!
    wl = {"entities": frozenset({"twitch"}), "false_positive_words": frozenset()}
    auto_ok, _ = triage_risk_item(
        {
            "review_required": True,
            "reasons": ["unknown_entity:MysteryPerson", "unknown_entity:Twitch"],
        },
        whitelist=wl,
    )
    assert auto_ok is False


def test_q70_weathering_race_grounds_wuwa_title():
    signals = semantic_review_signals(
        "I love playing Weathering Race every day.",
        "我每天都喜欢玩《鸣潮》。",
        source_language="en",
    )
    assert not any(s["reason"] == "ungrounded_title_added" for s in signals), signals


def test_q70_tricky_terms_contain_wuwa_22_official_lore_and_asr_variants():
    entries = json.loads((REPO_ROOT / "data" / "tricky_terms.json").read_text(encoding="utf-8"))
    by_folded: dict[str, str] = {}
    for entry in entries:
        folded = entry["pattern"].casefold()
        assert folded not in by_folded, f"Duplicate pattern: {entry['pattern']}"
        by_folded[folded] = entry["correct"]

    expected = {
        "imperator": "英白拉多",
        "tyrvine": "提尔芬",
        "turvin": "提尔芬",
        "tervin": "提尔芬",
        "fleur delise": "芙露德莉斯",
        "primus fenrico": "主座芬莱克",
        "fenrico": "芬莱克",
        "order of the deep": "隐海修会",
        "montelli": "莫塔里",
        "montellis": "莫塔里",
        "genshi": "今汐",
        "jue": "角",
        "cartithea": "卡提希娅",
        "cardathea": "卡提希娅",
        "cartathia": "卡提希娅",
        "cartacea": "卡提希娅",
        "vesalias": "翡萨烈",
        "phasalia": "翡萨烈",
        "phaselios": "翡萨烈",
        "thesalius": "翡萨烈",
        "rinnecita": "黎那汐塔",
        "rinocita": "黎那汐塔",
        "avonolium": "阿维纽林",
        "egla town": "埃格拉镇",
        "agla town": "埃格拉镇",
        "dracona": "夏空",
        "appster": "阿布",
    }
    for pat, correct in expected.items():
        assert by_folded.get(pat) == correct, (pat, by_folded.get(pat))


def test_q70_ko_flagged_hangul_residue_publishes_to_review_instead_of_crashing(
    tmp_path: Path, monkeypatch,
):
    from pipeline import long_video, main
    from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt

    source = tmp_path / "creator.ko.srt"
    output = tmp_path / "final.zh.srt"
    save_srt(str(source), [
        Subtitle(1, "00:00:01,000", "00:00:03,000", "시청해주셔서 감사합니다."),
        Subtitle(2, "00:00:03,500", "00:00:06,000", "히프리였습니다."),
    ])

    def fake_round1(input_path, output_path, **kwargs):
        rows = parse_srt(input_path)
        translated = []
        for row in rows:
            txt = "感谢大家的观看。" if "감사" in row.text else "我是히프리。"
            translated.append(Subtitle(row.id, row.start, row.end, txt))
        save_srt(output_path, translated)
        return 0

    monkeypatch.setattr(main, "run_pipeline", fake_round1)
    rc = long_video.run_long_video(
        str(source), str(source), str(output),
        "test", "unused", 8, "wuwa", False,
        source_language="ko",
        data_dir=str(REPO_ROOT / "data"),
    )
    assert rc == 0
    assert output.is_file()
    final_rows = parse_srt(str(output))
    assert any("히프리" in row.text for row in final_rows)
    paths = long_video._stage_paths(str(output), source_language="ko")
    risks = json.loads(Path(paths["risk_generated"]).read_text(encoding="utf-8"))["items"]
    assert any(
        item.get("review_required") and any("hangul_residue" in r for r in item.get("reasons", []))
        for item in risks
    )


def test_q70_write_reviewed_srt_allows_partial_review_but_enforces_clean_final(
    tmp_path: Path, monkeypatch,
):
    import pytest
    from pipeline.parser.srt_parser import Subtitle, save_srt
    from pipeline.postprocess.validate import ValidationError
    from web import jobs as jobs_module
    from web.private_cookie_store import PrivateCookieStore

    root = tmp_path / "jobs"
    root.mkdir()
    monkeypatch.setattr(jobs_module, "JOBS_ROOT", root)
    monkeypatch.setattr(jobs_module, "TRANSLATION_MEMORY_PATH", tmp_path / "tm.json")
    mgr = jobs_module.JobManager(PrivateCookieStore(
        tmp_path / "cookies", legacy_jobs_root=root, enforce_os_acl=False,
    ))
    try:
        ws = root / "kojob"
        ws.mkdir()
        r2 = ws / "final.round2.zh.srt"
        save_srt(str(r2), [
            Subtitle(1, "00:00:01,000", "00:00:03,000", "感谢观看。"),
            Subtitle(2, "00:00:03,500", "00:00:06,000", "我是히프리。"),
        ])
        job = {
            "id": "kojob",
            "created_at": jobs_module.now(),
            "updated_at": jobs_module.now(),
            "status": "completed",
            "stage": "Human review required",
            "progress": {"completed": 1, "total": 1},
            "inputs": {},
            "options": {"source_language": "ko"},
            "generation": 1,
            "workspace": str(ws),
            "artifacts": {"final.round2.zh.srt": str(r2)},
            "logs": [],
            "error": None,
        }
        mgr._save(job)
        # While cue #2 hangul_residue is still pending review, saving cue #1 succeeds
        items_pending = [
            {
                "key": "k1", "subtitle_id": 1, "review_required": True,
                "state": "resolved", "reasons": ["person_name_present"],
                "manual_text": "感谢大家的观看。",
            },
            {
                "key": "k2", "subtitle_id": 2, "review_required": True,
                "state": "review", "reasons": ["hangul_residue"],
                "manual_text": "",
            },
        ]
        mgr._write_reviewed_srt(job, items_pending, trigger_burn=False)
        assert (ws / "final.reviewed.zh.srt").is_file()

        # Once cue #2 is marked resolved WITHOUT removing Hangul, validation still blocks!
        items_bad_resolve = [
            items_pending[0],
            {**items_pending[1], "state": "resolved", "manual_text": "我是히프리。"},
        ]
        with pytest.raises(ValidationError):
            mgr._write_reviewed_srt(job, items_bad_resolve, trigger_burn=False)

        # Once cue #2 removes Hangul, validation passes cleanly!
        items_clean = [
            items_pending[0],
            {**items_pending[1], "state": "resolved", "manual_text": "我是希弗里。"},
        ]
        mgr._write_reviewed_srt(job, items_clean, trigger_burn=False)
        assert "希弗里" in (ws / "final.reviewed.zh.srt").read_text(encoding="utf-8-sig")
    finally:
        mgr.close()
