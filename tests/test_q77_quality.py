"""q77 regression tests covering all 8 universal fixes and counterexamples."""
import json
import sys
from types import SimpleNamespace
import pytest

from pipeline.candidates import build_source_union
from pipeline.config import Config
from pipeline.long_video import _evaluate_round_two_decision
from pipeline.parser.srt_parser import Subtitle, save_srt, timestamp_to_ms
from pipeline.preprocess.source_arbitration import (
    ArbitrationKnowledge,
    _extract_entity_candidates,
)
from pipeline.risk_queue import (
    _semantic_marker_issues,
    build_risk_queue,
    is_low_confidence_asr,
    load_whisper_confidence,
    triage_risk_item,
)
from pipeline.tools import whisper_transcribe as wt

STAMP = ("00:00:01,000", "00:00:02,000")


# ---- 1) transcribe_segment clock & input validation ----

@pytest.mark.parametrize("start,end,pad,window", [
    (60, 72, 0, "60,72"),
    (60, 72, 1.5, "58.5,73.5"),
    (0.25, 2, 1.5, "0.0,3.5"),
])
def test_single_clip_uses_same_clock_as_window(monkeypatch, start, end, pad, window):
    seen = []

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, path, **kwargs):
            seen.append(kwargs["clip_timestamps"])
            return [SimpleNamespace(start=start, end=end, text=" word ")], None

    monkeypatch.setattr(wt, "_preflight_cuda_runtime", lambda: None)
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeModel))
    result = wt.transcribe_segment("clip", start, end, padding_sec=pad)
    assert seen == [window]
    assert (result[0].start, result[0].end) == (wt.format_timestamp(start), wt.format_timestamp(end))
    assert result[0].text == "word"


def test_legacy_relative_window_clock():
    model = SimpleNamespace(transcribe=lambda *args, **kwargs: (
        [SimpleNamespace(start=1, end=3, text="offset")], None))
    result = wt._transcribe_window_with_model(model, "clip", 60, 72, "ja", 5)
    assert (result[0].start, result[0].end) == ("00:01:01,000", "00:01:03,000")


@pytest.mark.parametrize("start,end,pad", [
    (-1, 2, 0), (1, 2, -1), (1, 2, float("nan")),
    (float("nan"), 2, 0), (2, float("inf"), 0),
])
def test_invalid_clip_never_loads_model(monkeypatch, start, end, pad):
    monkeypatch.setattr(wt, "_preflight_cuda_runtime", lambda: pytest.fail("GPU loaded"))
    with pytest.raises(ValueError):
        wt.transcribe_segment("clip", start, end, padding_sec=pad)


# ---- 2) Non-VAD Whisper zero-duration prevention & repair ----

def test_non_vad_whisper_never_emits_zero_duration_cue(monkeypatch):
    def _w(text, start, end, prob=0.9):
        return SimpleNamespace(word=text, start=start, end=end, probability=prob)

    # Real nikki30-ja failure pattern: 0-duration お followed by 17s stretched 疲
    seg1 = SimpleNamespace(
        start=149.979, end=179.96, text="お疲れ様でした",
        avg_logprob=-0.9, no_speech_prob=0.35, compression_ratio=0.7,
        words=[
            _w("お", 149.979, 149.979, 0.0002),
            _w("疲", 149.979, 167.000, 0.51),
            _w("れ", 167.000, 167.800, 0.99),
            _w("様", 167.800, 178.340, 0.94),
            _w("でした", 178.340, 179.960, 0.96),
        ],
    )
    # Also an isolated zero-duration segment with no touching neighbor
    seg2 = SimpleNamespace(
        start=185.000, end=185.000, text="テスト",
        avg_logprob=-0.4, no_speech_prob=0.1, compression_ratio=1.0,
        words=[],
    )

    class FakeModel:
        def __init__(self, *a, **kw):
            pass

        def transcribe(self, *a, **kw):
            return iter([seg1, seg2]), SimpleNamespace(duration=190.0)

    monkeypatch.setattr(wt, "_preflight_cuda_runtime", lambda: [])
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeModel))
    conf_sink = []
    rows = wt.transcribe("dummy.wav", model_size="fake", language="ja", use_vad=False, _confidence_sink=conf_sink)
    assert rows and len(rows) == len(conf_sink)
    assert all(timestamp_to_ms(r.end) > timestamp_to_ms(r.start) for r in rows)
    assert rows[0].text.startswith("お疲")
    assert rows[-1].text == "テスト"


def test_strict_vad_still_rejects_isolated_zero_duration():
    isolated = [Subtitle(1, "00:00:05,000", "00:00:05,000", "孤立")]
    with pytest.raises(ValueError, match="孤立零时长"):
        wt._join_zero_duration(isolated, "ja", strict_vad=True)


# ---- 3) Whisper confidence sidecar binding & hardening ----

def _load_sidecar(tmp_path, *, language="ko", version=1, extra=None, **updates):
    source = tmp_path / "source.srt"
    save_srt(str(source), [Subtitle(1, *STAMP, "문을 열어")])
    entry = dict(id=1, start=STAMP[0], end=STAMP[1], text="문을 열어", mean_word_prob=0.34)
    entry.update(updates)
    file = source.with_suffix(".json")
    blob = dict(schema_version=version, language=language, cues=[entry] + (extra or []))
    file.write_text(json.dumps(blob), encoding="utf-8")
    return load_whisper_confidence(file, source_path=source, source_language="ko")


@pytest.mark.parametrize("change", [
    {"language": "en"}, {"text": "다른 문장"}, {"id": 2}, {"id": True},
    {"version": True}, {"end": "00:00:03,000"}, {"text": None},
])
def test_unbound_sidecar_row_never_applies(tmp_path, change):
    assert _load_sidecar(tmp_path, **change) == {}


def test_duplicate_sidecar_stamp_cannot_erase_low_signal(tmp_path):
    duplicate = dict(id=1, start=STAMP[0], end=STAMP[1], text="문을 열어", mean_word_prob=0.99)
    assert is_low_confidence_asr(_load_sidecar(tmp_path, extra=[duplicate])[STAMP])
    duplicate["mean_word_prob"] = 0.36
    assert is_low_confidence_asr(_load_sidecar(tmp_path, mean_word_prob=0.93, extra=[duplicate])[STAMP])


@pytest.mark.parametrize("counter", ["oops", [], {}, float("inf"), float("nan"), 1.5, True])
def test_invalid_consecutive_counter_does_not_crash_or_hide_signals(counter):
    assert is_low_confidence_asr(dict(mean_word_prob=0.21, consecutive_low_words=counter))
    assert not is_low_confidence_asr(dict(mean_word_prob=0.91, consecutive_low_words=counter))


def test_counter_string_compatibility():
    assert is_low_confidence_asr(dict(consecutive_low_words="2"))


def test_corrupted_or_hardlinked_sidecar_rejected(tmp_path):
    f = tmp_path / "meta.json"
    f.write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
    assert not load_whisper_confidence(f)
    f.write_text(json.dumps(dict(schema_version=1, language="ko", cues=[
        dict(id=1, start=STAMP[0], end=STAMP[1], mean_word_prob=0.1)])), encoding="utf-8")
    (tmp_path / "alias").hardlink_to(f)
    assert not load_whisper_confidence(f)


# ---- 4 & 5) JA negation (間もなく / 死ぬ / ぬ) & conditional (ば passive vs 仮定形) ----

@pytest.mark.parametrize("source,target,missing", [
    ("考える時間もなく、出発した。", "思考后出发了", True),
    ("考える時間もなく、出発した。", "没时间思考就出发了", False),
    ("驚く間もなく逃げた", "惊讶地逃走了", True),
    ("休むひまもなく歩いた", "休息后继续走", True),
    ("まもなく、到着いたします。", "即将抵达。", False),
    ("列車は間もなく到着します", "列车即将到站", False),
    ("もう間もなく到着します", "马上到站", False),
    ("間もなく到着しますが、降りられません", "到站后可以下车", True),
    # 死ぬ / native words with ぬ are NOT classical negation
    ("お前たちはここで死ぬ", "你们会死在这里", False),
    ("ぬくもりを感じる", "感受到温暖", False),
    ("たぬきが森にいた", "狸猫在森林里", False),
    ("ぬるいお茶を飲んだ", "喝了温茶", False),
    # Real classical negative 〜ぬ MUST still trigger negation_missing
    ("セフィロスとは逆らぬ因縁がある", "与萨菲罗斯有着宿命因缘", True),
    ("セフィロスとは逆らぬ因縁がある", "与萨菲罗斯有着无法违抗的因缘", False),
    ("決して許さぬ！", "绝对饶了你！", True),
    ("私にはできぬ", "我能做到", True),
    ("見ぬふりをする", "装作看见", True),
])
def test_ja_negation_precision_and_recall(source, target, missing):
    assert ("negation_missing" in _semantic_marker_issues(source, target, "ja")) is missing


@pytest.mark.parametrize("source,target,missing", [
    # Passive/lexical ば MUST NOT trigger condition_marker_missing
    ("かつて英雄と呼ばれた男", "曾被称为英雄的男人", False),
    ("オレは選ばれしも、やがて", "我虽是被选中之人，但终将", False),
    ("矢を飛ばす", "射出箭矢", False),
    ("そればかり考える", "光想着那件事", False),
    ("言葉はいらない", "不需要言语", False),
    ("がんばってね", "加油哦", False),
    # Real conditional 〜ば MUST still trigger condition_marker_missing
    ("行けば分かる", "去了就明白了", True),
    ("行けば分かる", "如果去了就会明白", False),
    ("雨ならば中止する", "下雨就取消", True),
    ("急がなければ間に合わない", "赶快走，来不及了", True),
])
def test_ja_conditional_ba_morphology(source, target, missing):
    assert ("condition_marker_missing" in _semantic_marker_issues(source, target, "ja")) is missing


# ---- 6) Universal EN pronoun-recipient mismatch ----

def _en_context_items(source: str):
    rows = [Subtitle(1, "00:00:00,000", "00:00:05,000", source)]
    cands = build_source_union(rows, [], source_language="en", primary_source="whisper")
    targets = [Subtitle(1, "00:00:00,000", "00:00:05,000", "请核对原文内容。")]
    return [r for r in build_risk_queue(cands, targets, source_language="en") if "asr_context_unverified" in r.reasons]


@pytest.mark.parametrize("source", [
    "All I could ever give me is a fleeting dream.",
    "We'll send us the letter tomorrow.",
    "I told me it would be fine.",
])
def test_en_recipient_mismatch_requires_human_audio_listening(monkeypatch, source):
    monkeypatch.setattr(Config, "RISK_TRUST_KEEP_SCOPE", "all")
    item, = _en_context_items(source)
    assert item.review_required and item.needs_audio_evidence
    sig, = [s for s in item.semantic_evidence if s["reason"] == "asr_context_unverified"]
    assert sig["source_span"] in source
    assert not triage_risk_item(dict(item.to_dict(), round2_decision="keep", round2_confidence=1.0), {})[0]


@pytest.mark.parametrize("source", [
    "I could give myself a break.",
    "I could give them a break.",
    "I let him give me a hand.",
    "We gave you a map.",
])
def test_en_normal_recipient_usage_has_no_alarm(source):
    assert not _en_context_items(source)


# ---- 7) Closed-class JA katakana pronouns not flagged as unknown_entity ----

def test_ja_katakana_pronouns_excluded_while_real_names_kept():
    ja = ArbitrationKnowledge(source_language="ja")
    cands = _extract_entity_candidates(
        "オレたちの敵は、かつて英雄と呼ばれた男、セフィロスだ", ja,
    )
    assert "オレ" not in cands
    assert "セフィロス" in cands
    cands2 = _extract_entity_candidates("ボクもキミもアイツもダメだ、クラウドを呼べ", ja)
    assert cands2 == ["クラウド"]


# ---- 8) Round 2 review introduced_hallucinated_name span masking ----

def test_round2_hallucination_gate_masks_known_terms_and_catches_new_names():
    base_item = {
        "key": "k1",
        "subtitle_id": 1,
        "start": "00:00:00,000",
        "end": "00:00:05,000",
        "english": "ラハイロイへ出発しよう",
        "source_text": "ラハイロイへ出発しよう",
        "translated": "我们出发前往那里吧",
        "reasons": ["term_mismatch"],
        "source_language": "ja",
        "term_hints": {"ラハイロイ": "拉海洛"},
    }
    ok_decision = {
        "decision": "replace",
        "confidence": 0.96,
        "text": "我们出发前往拉海洛吧",
        "source_span": "ラハイロイ",
        "reason": "fix term",
        "errors": [{
            "type": "word_sense",
            "severity": "major",
            "source_span": "ラハイロイ",
            "translation_span": "那里",
            "replacement": "拉海洛",
        }],
    }
    res_ok = _evaluate_round_two_decision(base_item, ok_decision, glossary={"ラハイロイ": "拉海洛"})
    assert res_ok["accepted"] is True, res_ok

    bad_decision = {
        "decision": "replace",
        "confidence": 0.96,
        "text": "我们出发前往拉海洛找泽尔卡恩吧",
        "source_span": "ラハイロイ",
        "reason": "invented name",
        "errors": [{
            "type": "word_sense",
            "severity": "major",
            "source_span": "ラハイロイ",
            "translation_span": "那里",
            "replacement": "拉海洛找泽尔卡恩",
        }],
    }
    res_bad = _evaluate_round_two_decision(base_item, bad_decision, glossary={"ラハイロイ": "拉海洛"})
    assert res_bad["accepted"] is False
    assert any("introduced_hallucinated_name:泽尔卡恩" in r for r in res_bad.get("validation_reasons", []))
