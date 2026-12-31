from dataclasses import replace

import pytest
from pipeline.candidates import SourceCandidate
from pipeline.parser.srt_parser import Subtitle, ms_to_timestamp as ts
from pipeline.preprocess.korean_overlap import align_timed_replies, borrows_next_utterance
from pipeline.preprocess.source_arbitration import arbitrate_candidates
from pipeline.preprocess.source_reconstruction import _evaluate_reconstruction_acceptance


def pair(primary, secondary, tail="아니"):
    left = SourceCandidate("s", ts(100), ts(2000), secondary_evidence=f"{secondary} {tail}",
                           source_language="ko", secondary_start=ts(100), secondary_end=ts(3200),
                           flags=["primary_missing", "union_overlap_clipped"])
    right = SourceCandidate("p", ts(2000), ts(5000), primary_evidence=primary,
                            source_language="ko", flags=["secondary_missing"])
    raw = [Subtitle(1, ts(100), ts(2650), secondary), Subtitle(2, ts(2650), ts(3200), tail)]
    return [left, right], raw


def test_separate_reply_does_not_disappear(tmp_path):
    rows, raw = pair("자, 우리 모두 내일 다시 만납시다.", "우리 모두 내일 다시 만납시다")
    main, tail = align_timed_replies(rows, raw)
    assert main.primary_evidence == rows[1].primary_evidence
    assert main.secondary_evidence == raw[0].text
    assert tail.secondary_evidence == "아니" and not tail.primary_evidence
    assert main.end == tail.start == raw[1].start and tail.end == raw[1].end
    assert "text_conflict" in main.flags
    units = arbitrate_candidates([main, tail], source_language="ko", data_dir=str(tmp_path))
    assert units[main.key].source_conflict and units[main.key].source_decision == "unresolved"
    assert units[tail.key].canonical_source_text == "아니"
    assert len(units) == 2


@pytest.mark.parametrize("left,right", [
    ("다들 경기를 보지 않기로 했다고 해요.", "다들 경기를 보지 않기로 했다고요"),
    ("자, 아이들이 모두 돌아왔습니다.", "아이들이 모두 돌아왔습니다"),
])
def test_tail_needs_its_own_recorded_time(left, right):
    rows, raw = pair(left, right, "자")
    assert align_timed_replies(rows, raw)[1].secondary_evidence == "자"
    for broken in [raw[:1], raw*2, [replace(raw[0], text="다른 발언"), raw[1]],
                   [raw[0], replace(raw[1], start=ts(1000))]]:
        assert align_timed_replies(rows, broken) == rows


@pytest.mark.parametrize("p,s", [
    ("우리 팀 점수가 31점입니다", "우리 팀 점수가 30점입니다"),
    ("지금 영화를 보지 않습니다", "지금 영화를 봅니다"),
    ("지금 이쪽으로 돌아갑니다?", "지금 이쪽으로 돌아갑니다"),
    ("오늘부터 모두 이쪽입니다", "오늘부터 모두 저쪽입니다"),
    ("이 단어가 맞아요", "이 단어가 맞아요"),
])
def test_do_not_retime_two_different_readings(p,s):
    rows, raw = pair(p,s)
    checked = align_timed_replies(rows, raw)
    assert len(checked) == len(rows)
    for prior, now in zip(rows, checked):
        assert replace(now, flags=prior.flags) == prior
        if "?" in p:
            assert now.flags == prior.flags + ["text_conflict"]
        else:
            assert now.flags == prior.flags


def test_neighbour_protection_only_blocks_newly_introduced_tail():
    assert borrows_next_utterance("문이 열리네", "문이 열리네 눈이 많이 오나 보다", "눈이 많이 오나 봐.")
    assert borrows_next_utterance("숲이 무슨", "숲이 무슨 색으로 변했어요?", "무슨 색으로 변했어요?")
    assert not borrows_next_utterance("이미 이쪽에 사람들이 모입니다", "이미 이쪽에 사람들이 모입니다", "이쪽에 사람들이 모입니다")
    assert not borrows_next_utterance("여기", "여기 괜찮아", "괜찮아")
    assert not borrows_next_utterance("좋군", "좋군 다음에는 먼저 돌아오세요", "다음에는 먼저 돌아오세요 그리고 식사합시다")

def test_disagreeing_questions_kept_for_review():
    rows, raw = pair("오늘 아침에 사람들이 모여 있어요?", "오늘 아침에 사람들이 모여 있어요")
    first, second = align_timed_replies(rows, raw)
    assert first.secondary_evidence == rows[0].secondary_evidence
    assert second.primary_evidence == rows[1].primary_evidence
    assert all("text_conflict" in x.flags for x in [first, second])


def test_neighbour_overlap_vetoes_otherwise_exact_rebuild():
    from pipeline.preprocess.source_arbitration import ArbitratedUnit
    unit = ArbitratedUnit("key", 0, 1500, "ko", "여기 있네", "여기 있네 눈이 많이 오나 보다",
                          canonical_source_text="여기 있네")
    assert _evaluate_reconstruction_acceptance(
        unit, unit.secondary_evidence, None, [], ["눈이 많이 오나 봐"]
    ) == ("rejected", ["next_utterance_overlap"])

def test_disputed_subject_with_a_shared_predicate_needs_both_readings():
    from pipeline.risk_queue import build_risk_queue
    a = SourceCandidate("a", ts(1000), ts(2600), source_language="ko",
                        secondary_evidence="동부 쪽 통행 제한이 어디까지였어?",
                        flags=["primary_missing", "union_overlap_clipped"],
                        secondary_start=ts(1000), secondary_end=ts(3200))
    b = SourceCandidate("b", ts(2600), ts(7600), source_language="ko",
                        primary_evidence="서부 마을 통행 제한은 어디까지였어?",
                        secondary_evidence="정말?", flags=["secondary_missing"])
    def conflicts(x, y):
        translated = [Subtitle(1, x.start, x.end, "东边通行限制到哪？"),
                      Subtitle(2, y.start, y.end, "西村通行限制到哪？")]
        return [r for r in build_risk_queue([x, y], translated)
                if "text_conflict" in r.reasons and r.review_required]
    assert len(conflicts(a, b)) == 2
    assert not conflicts(replace(a, secondary_end=a.end), b)
    assert not conflicts(a, replace(b, primary_evidence="아직 거기는 영업을 하지 않아요"))
    assert not conflicts(a, replace(b, primary_evidence="오늘 어디까지였어?"))
    assert not conflicts(a, replace(b, flags=[]))
    assert not conflicts(replace(a, source_language="ja"), replace(b, source_language="ja"))
    assert "text_conflict" not in a.flags + b.flags


@pytest.mark.parametrize("label", ["[한숨]", "[헉 소리]", "【박수】", "(웃음)", "[music]"])
def test_known_stage_cues_cannot_hide_a_borrowed_korean_question(label):
    from pipeline.preprocess.source_arbitration import ArbitratedUnit, ArbitrationKnowledge
    original = "이제 지도를 펴세요."
    question = "어느 길이 더 빠를까요?"
    proposal = original + " " + question
    unit = ArbitratedUnit("key", 0, 2400, "ko", original, proposal,
                          canonical_source_text=original)
    following = f"{label} 어느 길이\n[음악] 더 빠를까요?"
    assert _evaluate_reconstruction_acceptance(
        unit, proposal, ArbitrationKnowledge(), [], [following]
    ) == ("rejected", ["next_utterance_overlap"])


def test_korean_echo_compares_speech_but_keeps_meaningful_brackets():
    head = "제가 먼저 출발합니다."
    tail = "산 아래에서 기다려 주세요."
    assert borrows_next_utterance(head, head + " 산 [웃음] 아래에서 기다려 주세요.", tail)
    assert not borrows_next_utterance(head, head + tail, "[북쪽] " + tail)
    assert not borrows_next_utterance(head, head + tail, "산 [두 명] 아래에서 기다려 주세요.")
    assert not borrows_next_utterance(head, head + tail, "음악 " + tail)
    assert not borrows_next_utterance(head, head + tail, "[웃음] 산 아래에서 기다리지 마세요.")
    assert not borrows_next_utterance(head, head + "맞아요", "[배경 음악] 맞아요")
    assert not borrows_next_utterance(head, head + tail, "[음악] [웃음]")
    assert not borrows_next_utterance(head + tail, head + tail, "[박수] " + tail)
    assert not borrows_next_utterance(head + "산 [웃음] 아래에서 기다려 주세요.",
                                     head + tail, "[박수] " + tail)
