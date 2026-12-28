"""q75 offline unit and counterexample tests: Whisper chunking, acoustic confidence,
trilingual fragment/negation/condition rules, and common sentence-start words.
No network, no protected files, no real provider calls.
"""
import json
import sys
import types
from types import SimpleNamespace

import pytest

from pipeline.candidates import SourceCandidate
from pipeline.config import Config
from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.parser.srt_parser import Subtitle
from pipeline.risk_queue import (
    AUTOMATIC_REVIEW_REASONS,
    MANUAL_REVIEW_REASONS,
    TRIAGE_REQUIRED_HUMAN_REASONS,
    _is_incomplete_fragment,
    _semantic_marker_issues,
    build_risk_queue,
    is_low_confidence_asr,
    load_whisper_confidence,
    triage_risk_item,
)
from pipeline.tools import whisper_transcribe as wt


def _word(text: str, start: float, end: float, prob: float = 0.95):
    return SimpleNamespace(word=text, start=start, end=end, probability=prob)


def _run_mock_whisper(monkeypatch, segments, *, language="en", use_vad=False,
                      confidence_output=None, duration=15.0):
    monkeypatch.setattr(wt, "_preflight_cuda_runtime", lambda: None)
    monkeypatch.setattr(wt, "_vad_import_safe", lambda: True)

    class Model:
        def __init__(self, *a, **kw):
            pass

        def transcribe(self, *a, **kw):
            return iter(segments), SimpleNamespace(duration=duration)

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Model))
    return wt.transcribe(
        "synthetic.wav", model_size="test", language=language,
        use_vad=use_vad, confidence_output=confidence_output,
    )


def test_en_abbreviation_does_not_split_sentence_mid_title(monkeypatch):
    seg = SimpleNamespace(
        start=1.0, end=4.5, text="Dr. Lily, do you know?",
        avg_logprob=-0.2, no_speech_prob=0.05, compression_ratio=1.2,
        words=[
            _word(" Dr.", 1.0, 1.4, 0.5),
            _word(" Lily,", 1.5, 1.9, 0.9),
            _word(" do", 2.0, 2.3, 0.99),
            _word(" you", 2.3, 2.6, 0.99),
            _word(" know?", 2.6, 3.1, 0.99),
        ],
    )
    rows = _run_mock_whisper(monkeypatch, [seg], language="en")
    assert [r.text for r in rows] == ["Dr. Lily, do you know?"]

    # A genuine terminal period still flushes, and Dr. before a long pause still splits.
    seg2 = SimpleNamespace(
        start=1.0, end=5.0, text="Done. Next?",
        avg_logprob=-0.2, no_speech_prob=0.05, compression_ratio=1.2,
        words=[
            _word(" Done.", 1.0, 1.5, 0.99),
            _word(" Next?", 1.6, 2.1, 0.99),
        ],
    )
    rows2 = _run_mock_whisper(monkeypatch, [seg2], language="en")
    assert [r.text for r in rows2] == ["Done.", "Next?"]


def test_ja_bound_prefix_stays_attached_and_clamps_chime_start(monkeypatch):
    seg = SimpleNamespace(
        start=36.33, end=41.50, text="お客様、食事の時間になりました",
        avg_logprob=-0.14, no_speech_prob=0.75, compression_ratio=1.28,
        words=[
            _word("お", 36.33, 36.85, 0.08),
            _word("客", 38.64, 38.70, 0.45),
            _word("様、", 38.70, 38.92, 0.90),
            _word("食事の時間になりました", 39.46, 41.50, 0.98),
        ],
    )
    rows = _run_mock_whisper(monkeypatch, [seg], language="ja")
    assert len(rows) == 1
    assert rows[0].text == "お客様、食事の時間になりました"
    # Early chime onset (36.33s) is clamped near real word onset (38.34s).
    assert rows[0].start == "00:00:38,340"
    assert rows[0].end == "00:00:41,500"


def test_six_second_forced_split_prefers_clause_comma(monkeypatch):
    seg = SimpleNamespace(
        start=0.0, end=6.5,
        text="Dear passengers, if you have questions, walk down the carriage and speak with the conductor.",
        avg_logprob=-0.2, no_speech_prob=0.01, compression_ratio=1.4,
        words=[
            _word(" Dear", 0.0, 0.5, 0.98),
            _word(" passengers,", 0.5, 1.1, 0.99),
            _word(" if", 1.5, 1.8, 0.99),
            _word(" you", 1.8, 2.0, 0.99),
            _word(" have", 2.0, 2.3, 0.99),
            _word(" questions,", 2.3, 2.9, 0.99),
            _word(" walk", 3.1, 3.6, 0.99),
            _word(" down", 3.6, 4.1, 0.99),
            _word(" the", 4.1, 4.5, 0.99),
            _word(" carriage", 4.5, 5.1, 0.99),
            _word(" and", 5.1, 5.5, 0.99),
            _word(" speak", 5.5, 5.9, 0.99),
            _word(" with", 5.9, 6.1, 0.99),
            _word(" the", 6.1, 6.2, 0.99),
            _word(" conductor.", 6.2, 6.5, 0.99),
        ],
    )
    rows = _run_mock_whisper(monkeypatch, [seg], language="en")
    assert [r.text for r in rows] == [
        "Dear passengers, if you have questions,",
        "walk down the carriage and speak with the conductor.",
    ]


def test_confidence_sidecar_is_opt_in_and_tracks_low_prob_runs(tmp_path, monkeypatch):
    seg = SimpleNamespace(
        start=10.0, end=12.5, text="We are arriving at the peak vector.",
        avg_logprob=-0.47, no_speech_prob=0.34, compression_ratio=1.2,
        words=[
            _word(" We", 10.0, 10.2, 0.95),
            _word(" are", 10.2, 10.4, 0.95),
            _word(" arriving", 10.4, 10.9, 0.95),
            _word(" at", 10.9, 11.0, 0.95),
            _word(" the", 11.0, 11.2, 0.95),
            _word(" peak", 11.2, 11.7, 0.14),
            _word(" vector.", 11.7, 12.2, 0.19),
        ],
    )
    # Default mode creates no extra files.
    _run_mock_whisper(monkeypatch, [seg], language="en")
    assert list(tmp_path.iterdir()) == []

    sidecar = tmp_path / "out.srt.whisper-confidence.json"
    rows = _run_mock_whisper(monkeypatch, [seg], language="en", confidence_output=str(sidecar))
    assert len(rows) == 1 and sidecar.is_file()
    loaded = load_whisper_confidence(sidecar)
    entry = loaded[(rows[0].start, rows[0].end)]
    assert entry["consecutive_low_words"] == 2
    assert entry["non_initial_min_prob"] == 0.14
    assert is_low_confidence_asr(entry)


@pytest.mark.parametrize("lang,source,target,expected", [
    ("ja", "お", "各", True),
    ("ja", "え？", "嗯？", False),
    ("ja", "あ！", "啊！", False),
    ("ja", "はい", "好", False),
    ("ko", "이", "这", True),
    ("ko", "응", "嗯", False),
    ("ko", "가", "走", False),
    ("ko", "열차 복도를 따라 정원판으로", "沿列车走廊前往的", True),
    ("en", "walk down the carriage and speak", "沿车厢走到温室，与", True),
    ("en", "Walk down the carriage.", "沿车厢走下去。", False),
])
def test_trilingual_orphan_and_fragment_detection(lang, source, target, expected):
    assert _is_incomplete_fragment(source, target, lang) is expected


@pytest.mark.parametrize("lang,source,target,flag,expected", [
    # JA false-negative lexical compounds
    ("ja", "まもなく、迷子の駅に到着いたします。", "即将抵达迷路站", "negation_missing", False),
    ("ja", "間もなく到着いたします", "即将抵达", "negation_missing", False),
    ("ja", "少なくとも三回確認してください", "请至少确认三次", "negation_missing", False),
    ("ja", "非常に美しい景色だ", "非常美丽的景色", "negation_missing", False),
    # JA counterexamples: real negation alongside lexical compound MUST still trigger
    ("ja", "まもなく到着しません", "即将抵达", "negation_missing", True),
    ("ja", "間もなく出発しない", "即将出发", "negation_missing", True),
    ("ja", "非常に良くない結果だ", "极好的结果", "negation_missing", True),
    # JA lexical negation pairs
    ("ja", "もう君の夢が制御できなくなっていることに", "你的梦已经失控了", "negation_missing", False),
    ("ja", "意識がない状態で運ばれた", "在失去意识的状态下被送走", "negation_missing", False),
    ("ja", "この薬は効果がない", "这药失效了", "negation_missing", False),
    # JA lexical negation counterexamples
    ("ja", "制御できなくなっても諦めない", "就算失控也要放弃", "negation_missing", True),
    ("ja", "もう君の夢が制御できなくなっている", "你的梦正在发生变化", "negation_missing", True),
    ("ja", "意識がないし動けない", "失去意识而且动了起来", "negation_missing", True),
    # EN negative tag questions
    ("en", "You've found it too, haven't you?", "你也找到了，对吧？", "negation_missing", False),
    ("en", "It's getting late, isn't it?", "天色晚了，是吧？", "negation_missing", False),
    ("en", "They know the route, don't they?", "他们认路，对吧？", "negation_missing", False),
    # EN negative tag counterexamples
    ("en", "You've never found it, haven't you?", "你也找到了，对吧？", "negation_missing", True),
    ("en", "You haven't found it yet.", "你已经找到了，对吧？", "negation_missing", True),
    ("en", "You didn't leave, did you?", "你走了，对吧？", "negation_missing", True),
    # EN & JA formal conditional 如有 / 若
    ("en", "If you have any questions, ask the conductor.", "如有任何疑问，请询问列车长。", "condition_marker_missing", False),
    ("ja", "ご不便な点がございましたらお知らせください", "如有不便之处请告知", "condition_marker_missing", False),
    ("ja", "雨が降れば中止です", "若下雨就取消", "condition_marker_missing", False),
    ("en", "If you have any questions, ask.", "你有疑问，请问吧。", "condition_marker_missing", True),
    # KO real misheard negative MUST stay flagged
    ("ko", "릴리 선생, 선생이 무슨 짓을 했는지 알고는 없나?", "莉莉老师，你知道自己做了什么吗？", "negation_missing", True),
])
def test_universal_semantic_markers_and_counterexamples(lang, source, target, flag, expected):
    assert (flag in _semantic_marker_issues(source, target, lang)) is expected


def test_acoustic_low_confidence_requires_human_and_ignores_clean_onset(monkeypatch):
    assert "asr_low_confidence" in MANUAL_REVIEW_REASONS
    assert "asr_low_confidence" in TRIAGE_REQUIRED_HUMAN_REASONS
    assert "asr_low_confidence" not in AUTOMATIC_REVIEW_REASONS

    cands = [
        SourceCandidate("k1", "00:00:01,000", "00:00:03,000", primary_evidence="Hello everyone."),
        SourceCandidate("k2", "00:00:04,000", "00:00:06,000", primary_evidence="We arrive at peak vector."),
    ]
    subs = [
        Subtitle(1, "00:00:01,000", "00:00:03,000", "大家好。"),
        Subtitle(2, "00:00:04,000", "00:00:06,000", "我们抵达峰值向量。"),
    ]
    # Without confidence sidecar -> zero drift.
    assert build_risk_queue(cands, subs, source_language="en") == []

    conf = {
        # Clean cue with noisy first onset token only -> must NOT fire.
        ("00:00:01,000", "00:00:03,000"): {
            "avg_logprob": -0.22, "no_speech_prob": 0.05,
            "min_word_prob": 0.08, "mean_word_prob": 0.89,
            "non_initial_min_prob": 0.94, "consecutive_low_words": 0,
        },
        # Degraded homophone run -> MUST fire and request audio evidence.
        ("00:00:04,000", "00:00:06,000"): {
            "avg_logprob": -0.47, "no_speech_prob": 0.34,
            "min_word_prob": 0.13, "mean_word_prob": 0.73,
            "non_initial_min_prob": 0.13, "consecutive_low_words": 2,
        },
    }
    items = build_risk_queue(cands, subs, source_language="en", asr_confidence=conf)
    assert len(items) == 1
    assert items[0].subtitle_id == 2
    assert "asr_low_confidence" in items[0].reasons
    assert items[0].review_required and items[0].needs_audio_evidence
    for scope in ("off", "names", "all"):
        monkeypatch.setattr(Config, "RISK_TRUST_KEEP_SCOPE", scope)
        assert not triage_risk_item(
            dict(items[0].to_dict(), round2_decision="keep", round2_confidence=1.0), {},
        )[0]


def test_common_announcement_words_do_not_mask_unknown_proper_nouns():
    for text in ("Attention passengers.", "Dear passengers.", "Madam.", "Aim..."):
        hits = [
            d["surface"] for d in resolve_entity_candidates(text, {}, source_language="en", policy="contextual-ordinary-v1")
            if d.get("classification") == "possible_entity"
        ]
        assert hits == []
    real_hits = [
        d["surface"] for d in resolve_entity_candidates(
            "I am the current owner of the Sam Noir.", {}, source_language="en", policy="contextual-ordinary-v1",
        )
        if d.get("classification") == "possible_entity"
    ]
    assert "Sam Noir" in real_hits


def test_clause_split_skips_reduplication_comma(monkeypatch):
    seg = SimpleNamespace(
        start=0.0, end=7.0,
        text="It is a story teaser, you know, since she is a very, very important character now.",
        avg_logprob=-0.15, no_speech_prob=0.01, compression_ratio=1.3,
        words=[
            _word(" It", 0.0, 0.3, 0.99),
            _word(" is", 0.3, 0.5, 0.99),
            _word(" a", 0.5, 0.7, 0.99),
            _word(" story", 0.7, 1.2, 0.99),
            _word(" teaser,", 1.2, 1.7, 0.99),
            _word(" you", 1.7, 2.0, 0.99),
            _word(" know,", 2.0, 2.5, 0.99),
            _word(" since", 2.7, 3.1, 0.99),
            _word(" she", 3.1, 3.4, 0.99),
            _word(" is", 3.4, 3.7, 0.99),
            _word(" a", 3.7, 3.9, 0.99),
            _word(" very,", 3.9, 4.4, 0.99),
            _word(" very", 4.5, 5.0, 0.99),
            _word(" important", 5.0, 5.7, 0.99),
            _word(" character", 5.7, 6.4, 0.99),
            _word(" now.", 6.4, 7.0, 0.99),
        ],
    )
    rows = _run_mock_whisper(monkeypatch, [seg], language="en")
    assert [r.text for r in rows] == [
        "It is a story teaser, you know,",
        "since she is a very, very important character now.",
    ]


@pytest.mark.parametrize("source,target,expected", [
    ("안 돼, 안 돼, 다른 향으로", "不行，不行，换个方向", False),
    ("그 사람의 목적은", "那个人的目的", False),
    ("열차 복도를 따라 정원판으로", "沿列车走廊前往的", True),
    ("열차 복도를 따라 정원판으로", "沿列车走廊，向", True),
])
def test_ko_fragment_avoids_complete_noun_morphemes(source, target, expected):
    assert _is_incomplete_fragment(source, target, "ko") is expected


def test_clause_split_skips_early_comma_when_tail_exceeds_six_seconds(monkeypatch):
    seg = SimpleNamespace(
        start=0.0, end=9.6,
        text="It is a teaser, you know, since she is a very, very important character who plays a huge role in this second half.",
        avg_logprob=-0.15, no_speech_prob=0.01, compression_ratio=1.3,
        words=[
            _word(" It", 0.0, 0.4, 0.99),
            _word(" is", 0.4, 0.7, 0.99),
            _word(" a", 0.7, 0.9, 0.99),
            _word(" teaser,", 0.9, 1.5, 0.99),
            _word(" you", 1.5, 2.0, 0.99),
            _word(" know,", 2.0, 2.8, 0.99),
            _word(" since", 2.9, 3.3, 0.99),
            _word(" she", 3.3, 3.6, 0.99),
            _word(" is", 3.6, 3.9, 0.99),
            _word(" a", 3.9, 4.1, 0.99),
            _word(" very,", 4.1, 4.6, 0.99),
            _word(" very", 4.6, 5.0, 0.99),
            _word(" important", 5.0, 5.4, 0.99),
            _word(" character", 5.4, 5.8, 0.99),
            _word(" who", 5.8, 6.2, 0.99),
            _word(" plays", 6.2, 6.8, 0.99),
            _word(" a", 6.8, 7.0, 0.99),
            _word(" huge", 7.0, 7.5, 0.99),
            _word(" role", 7.5, 8.0, 0.99),
            _word(" in", 8.0, 8.3, 0.99),
            _word(" this", 8.3, 8.7, 0.99),
            _word(" second", 8.7, 9.2, 0.99),
            _word(" half.", 9.2, 9.6, 0.99),
        ],
    )
    rows = _run_mock_whisper(monkeypatch, [seg], language="en")
    # Early comma ("you know,") leaves 6.7s > 6.0s; must fall back cleanly to 2 balanced cues, never 3 with orphan tail.
    assert len(rows) == 2
    assert rows[-1].text.startswith("who ") and rows[-1].text.endswith("second half.")


