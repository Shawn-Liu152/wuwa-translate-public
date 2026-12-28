from types import SimpleNamespace as NS

import pytest

from pipeline.preprocess import asr_normalize
from pipeline.tools import whisper_transcribe as wt
from pipeline.risk_queue import _semantic_marker_issues, build_risk_queue, triage_risk_item
from pipeline.candidates import build_source_union
from pipeline.parser.srt_parser import Subtitle
from pipeline.config import Config


def test_name_suffix_warning_requires_both_timed_alias_and_independent_spelling(monkeypatch):
    fixes = {"なみさん": "ナミ"}
    monkeypatch.setattr(asr_normalize, "load_asr_corrections", lambda: fixes)
    original = "まななみさんが来た"
    canonical = asr_normalize.normalize_asr_text(original, fixes)
    meta = {("00:00:00,100", "00:00:02,000"): {"text": original}}
    def hits(text):
        return [i for i in queue("ja", text, "她来了", meta) if "asr_context_unverified" in i.reasons]
    assert not hits(canonical)
    meta[("00:00:07,000", "00:00:08,000")] = {"text": "まななみは元気"}
    assert not hits(original)
    issue, = hits(canonical)
    assert issue.review_required and issue.needs_audio_evidence
    assert "まななみさん" in str(issue.semantic_evidence)
    assert not hits("ナミが来た")
    meta[("00:00:00,100", "00:00:02,000")] = {"text": "なみさんが来た"}
    assert not hits(canonical)


@pytest.mark.parametrize("source,target,missing", [
    ("私しかいません", "只有我", False), ("一人しかいない", "只有一个人", False),
    ("君しかいない", "有你", True), ("彼しかいないが、来ない", "只有他，他会来", True),
    ("一人しかいない", "有很多人", True), ("誰もいない", "只有他", True),
])
def test_ja_restrictive_negative(source, target, missing):
    assert ("negation_missing" in _semantic_marker_issues(source, target, "ja")) == missing


def queue(lang, src, tr, meta=None):
    row = Subtitle(1, "00:00:00,000", "00:00:05,000", src)
    out = Subtitle(1, row.start, row.end, tr)
    return build_risk_queue(build_source_union([row], [], source_language=lang), [out],
                            source_language=lang, asr_confidence=meta)


@pytest.mark.parametrize("source,target,warn", [
    ("문을 연 건 너였잖아.", "开门的明明是我。", True),
    ("문을 연 건 너였잖아.", "开门的明明是你。", False),
    ("결정한 사람은 나였어.", "作决定的人是你。", True),
    ("결정한 사람은 나였어.", "作决定的人是我。", False),
    ("내가 찾은 건 너야.", "我找的人是你。", False),
    ("내가 문을 열었어.", "是我开的门。", False),
])
def test_focus_role(monkeypatch, source, target, warn):
    monkeypatch.setattr(Config, "RISK_TRUST_KEEP_SCOPE", "all")
    hits = [x for x in queue("ko", source, target) if "subject_object_unverified" in x.reasons]
    assert bool(hits) == warn
    if warn:
        assert hits[0].review_required
        assert not triage_risk_item(dict(hits[0].to_dict(),round2_decision="keep",round2_confidence=1), {})[0]


def test_recovered_evidence_survives_coalescing(monkeypatch):
    monkeypatch.setattr(Config, "RISK_TRUST_KEEP_SCOPE", "all")
    stamp = ("00:00:01,000", "00:00:04,000")
    meta = {stamp:dict(window_review="preceding_gap",text="記録",alternative="候補を確認")}
    hits = [x for x in queue("ja", "この記録を確認する", "核对记录", meta)
            if "asr_context_unverified" in x.reasons]
    assert len(hits) == 1 and hits[0].needs_audio_evidence and hits[0].review_required
    assert "候補を確認" in str(hits[0].semantic_evidence)
    assert "候補" not in hits[0].source_text and "候補" not in hits[0].translated
    assert not triage_risk_item(dict(hits[0].to_dict(),round2_decision="keep",round2_confidence=1), {})[0]
    assert not any("asr_context_unverified" in x.reasons for x in queue(
        "ja", "この記録を確認する", "核对记录", {("00:00:06,000","00:00:07,000"):meta[stamp]}))


def seg(text, a, b, prob=-.18):
    return NS(text=text, start=a, end=b, avg_logprob=prob, no_speech_prob=.02, words=[
        NS(word=text, start=a, end=b, probability=.95)])


@pytest.mark.parametrize("bad", ["anchor", "overrun", "silence", "repeated", "overlap", "confidence", "nan"])
def test_retry_never_overwrites_on_doubt(bad):
    rows = [seg("今日は朝から",0,2),seg("港に行って",2,4),seg("船に乗りました",4,6)]
    if bad == "anchor": rows[0].words[0].word = "昨日は昼から"
    if bad == "overrun": rows[-1].words[0].end = 12
    if bad == "silence": rows[-1].no_speech_prob = .97
    if bad == "repeated": rows[-1] = seg("港に行って",4,6)
    if bad == "overlap": rows[-1].words[0].start = 3
    if bad == "confidence": rows[-1].avg_logprob = -.99
    if bad == "nan": rows[-1].avg_logprob = float("nan")
    assert not wt._verified_expansion("今日は朝から", rows, 6)


def test_anchored_expansion():
    rows = [seg("今日は朝から",0,2),seg("港に行って",2,4),seg("船に乗りました",4,6)]
    assert wt._verified_expansion("今日は朝から", rows, 6)
