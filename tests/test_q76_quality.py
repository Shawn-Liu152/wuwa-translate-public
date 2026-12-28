"""q76 regression tests: Whisper hyphen attachment, EN morphological entity guard, JA/KO entity & hallucination fixes."""
import sys
from types import SimpleNamespace
import pytest

from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.preprocess.source_arbitration import (
    ArbitratedUnit,
    ArbitrationKnowledge,
    _extract_entity_candidates,
    _is_zh_transliteration,
    detect_hallucinated_entities,
)
from pipeline.tools import whisper_transcribe as wt


def _word(text: str, start: float, end: float, prob: float = 0.95):
    return SimpleNamespace(word=text, start=start, end=end, probability=prob)


def _run_mock_whisper(monkeypatch, segments, language="en"):
    class FakeModel:
        def __init__(self, *a, **kw):
            pass

        def transcribe(self, *a, **kw):
            return iter(segments), SimpleNamespace(duration=segments[-1].end)

    monkeypatch.setattr(wt, "_preflight_cuda_runtime", lambda: [])
    monkeypatch.setattr(wt, "_select_vad_runtime", lambda: True)
    monkeypatch.setattr(wt, "_vad_import_safe", lambda: True)
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeModel))
    return wt.transcribe("dummy.wav", model_size="fake", language=language, use_vad=False)


def test_whisper_preserves_hyphen_and_contraction_attachment(monkeypatch):
    seg = SimpleNamespace(
        start=0.0, end=3.5,
        text="You may deploy your long-distance traversal.",
        avg_logprob=-0.15, no_speech_prob=0.01, compression_ratio=1.2,
        words=[
            _word(" You", 0.0, 0.3),
            _word(" may", 0.3, 0.6),
            _word(" deploy", 0.6, 1.1),
            _word(" your", 1.1, 1.4),
            _word(" long", 1.4, 1.8),
            _word("-distance", 1.8, 2.5),
            _word(" traversal.", 2.5, 3.5),
        ],
    )
    rows = _run_mock_whisper(monkeypatch, [seg], language="en")
    assert [r.text for r in rows] == ["You may deploy your long-distance traversal."]


def test_whisper_never_splits_before_hyphen_attached_subword(monkeypatch):
    seg = SimpleNamespace(
        start=0.0, end=12.0,
        text="La-ha-ha-la-ha",
        avg_logprob=-0.2, no_speech_prob=0.1, compression_ratio=1.2,
        words=[
            _word(" La", 0.0, 1.0),
            _word("-ha", 1.0, 2.0),
            _word("-ha", 2.0, 3.0),
            _word("-la", 3.0, 4.0),
            _word("-ha", 4.0, 12.0),
        ],
    )
    rows = _run_mock_whisper(monkeypatch, [seg], language="en")
    assert [r.text for r in rows] == ["La-ha-ha-la-ha"]


@pytest.mark.parametrize("text", [
    "Partly a violation, wouldn't you say?",
    "Surely you might consider indulging yourself.",
    "Initiating criticality protocol.",
    "Activating backup power now.",
    "Detected an anomaly ahead.",
    "Darkness falls over the valley.",
    "Hopeless as it seems, we continue.",
    "Dangerous currents lie beneath.",
])
def test_en_sentence_initial_derivational_morphology_not_flagged(text):
    hits = [
        d["surface"]
        for d in resolve_entity_candidates(text, {}, source_language="en", policy="contextual-ordinary-v1")
        if d.get("classification") == "possible_entity"
    ]
    assert hits == []


@pytest.mark.parametrize("text,expected", [
    # Pinyin -ing names & real proper nouns MUST still be flagged when outside glossary
    ("Buling arrived early.", "Buling"),
    ("Zhaoming left a message.", "Zhaoming"),
    ("Rulah is waiting.", "Rulah"),
    ("Welcome to Star Torch Academy.", "Star Torch Academy"),
    ("I am the current owner of the Sam Noir.", "Sam Noir"),
    # Mid-sentence capitalized words are NOT filtered by sentence-initial morphology
    ("We met Initiating at the gate.", "Initiating"),
    ("She visited Partly yesterday.", "Partly"),
    # Existing q31 contract words stay intact
    ("Barrel arrived.", "Barrel"),
    ("Plow arrived.", "Plow"),
])
def test_en_real_entities_and_mid_sentence_names_still_flagged(text, expected):
    hits = [
        d["surface"]
        for d in resolve_entity_candidates(text, {}, source_language="en", policy="contextual-ordinary-v1")
        if d.get("classification") == "possible_entity"
    ]
    assert expected in hits


def test_ko_entity_extractor_handles_quotative_copula_and_composite_verbs():
    ko = ArbitrationKnowledge(source_language="ko")
    # Quotative copula extracts real unknown name "메타"
    assert "메타" in _extract_entity_candidates("난 메타라고 해", ko)
    # Composite verbal endings & -껏 adverbs & universal titles are filtered
    cands = _extract_entity_candidates(
        "릴리 선생, 선생이 무슨 짓을 했는지 알고는 없나?", ko,
    )
    assert "릴리" in cands
    for bogus in ("선생", "선생이", "알고는", "없나"):
        assert bogus not in cands
    cands2 = _extract_entity_candidates(
        "저 모처럼 올드헤든에 왔는데 마음껏 돈을 쓰며 즐겨보는 건 어때?", ko,
    )
    assert "올드헤든에" in cands2
    assert "마음껏" not in cands2
    assert "즐겨보는" not in cands2
    # Regression: non-verb stem + particle stays preserved
    assert "아인르드는" in _extract_entity_candidates("아인르드는", ko)


def test_zh_hallucination_spans_avoid_slicing_and_two_char_false_positives():
    ja_k = ArbitrationKnowledge(source_language="ja")
    ko_k = ArbitrationKnowledge(source_language="ko")

    def unit(lang, src, unknowns):
        return ArbitratedUnit(
            key="1", start_ms=0, end_ms=3000, source_language=lang,
            primary_evidence=src, secondary_evidence="", canonical_source_text=src,
            source_decision="primary", source_confidence=0.5, source_conflict=False,
            reasons=[], unknown_entities=unknowns,
        )

    # "晚安" (1/2 translit) MUST NOT be flagged; "阿普姆" MUST be flagged
    r_ja = detect_hallucinated_entities("晚安，我的阿普姆", unit("ja", "おやすみなさい、私のアプム", ["アプム"]), ja_k)
    assert r_ja == ["阿普姆"]

    # "我叫梅塔" MUST cleanly extract "梅塔" without "我叫"
    r_ko1 = detect_hallucinated_entities("我叫梅塔，是心之集域的本地人", unit("ko", "난 메타라고 해", ["메타"]), ko_k)
    assert r_ko1 == ["梅塔"]

    # "一趟奥尔海登" MUST NOT slice into "一趟奥尔"; extracts intact "奥尔海登"
    r_ko2 = detect_hallucinated_entities(
        "我难得来一趟奥尔海登，不如尽情花钱好好享受一下？",
        unit("ko", "저 모처럼 올드헤든에 왔는데", ["올드헤든에"]), ko_k,
    )
    assert r_ko2 == ["奥尔海登"]

    # "莉莉老师" MUST extract "莉莉" without honorific suffix
    r_ko3 = detect_hallucinated_entities(
        "莉莉老师，你知道自己做了什么吗？",
        unit("ko", "릴리 선생", ["릴리"]), ko_k,
    )
    assert r_ko3 == ["莉莉"]

    # Full 7-char station name stays intact rather than truncated at 4 chars
    r_ja2 = detect_hallucinated_entities(
        "即将抵达莉莉安莱弗雷克",
        unit("ja", "リリオンライフレイクに間もなく到着いたします", ["リリオンライフレイク"]), ja_k,
    )
    assert r_ja2 == ["莉莉安莱弗雷克"]

    # Ordinary 2-char Chinese words containing 1 translit char are never transliterations
    for word in ("晚安", "安全", "香气", "东西", "夏天", "温柔", "比较", "特别", "胜利", "心里"):
        assert not _is_zh_transliteration(word)
    for name in ("梅塔", "莉莉", "菲比", "露帕", "琳奈", "梅卡乌特"):
        assert _is_zh_transliteration(name)


def test_term_senses_build_up_and_pull_for_natural_translations():
    from pipeline.translate.term_senses import scoped_term_hints, has_term_translation

    # "build-up" / "build up" is narrative pacing, not character Build -> 配装
    assert "Build" not in scoped_term_hints(
        "The first half was a really good build-up.", {"Build": "配装"}, "en",
    )
    assert "Build" not in scoped_term_hints(
        "It helps build up the tension.", {"Build": "配装"}, "en",
    )
    # Standalone character build MUST still bind Build -> 配装
    assert scoped_term_hints(
        "Here is my best Echo build for her.", {"Build": "配装"}, "en",
    ).get("Build") == "配装"
    assert scoped_term_hints(
        "Good build-up, now check her build.", {"Build": "配装"}, "en",
    ).get("Build") == "配装"

    # "pull for her" naturally translated as "抽她" satisfies Pull -> 抽卡
    assert has_term_translation(
        "Pull", "抽卡", "我其实真的很想抽她",
        source="I actually really want to pull for her", source_language="en",
    )
    # Counterexamples: real missing translation or non-gacha "抽" compound MUST still fail
    assert not has_term_translation(
        "Pull", "抽卡", "我真的很喜欢她",
        source="I actually really want to pull for her", source_language="en",
    )
    assert not has_term_translation(
        "Pull", "抽卡", "这个画面太抽象了",
        source="I want to pull for her", source_language="en",
    )
    assert not has_term_translation(
        "Pull", "抽卡", "拉一下这个开关",
        source="Pull the lever now", source_language="en",
    )

