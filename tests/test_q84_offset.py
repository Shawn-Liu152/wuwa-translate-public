import pytest

from pipeline.candidates import build_source_union
from pipeline.parser.srt_parser import Subtitle, ms_to_timestamp
from pipeline.preprocess.source_arbitration import arbitrate_candidates


def cue(i, start, end, text):
    return Subtitle(i, ms_to_timestamp(start), ms_to_timestamp(end), text)


def union(a, b, lang="ko", start=3150):
    return build_source_union([cue(1, start, start+2600, a)],
                              [cue(2, 0, 2000, b)], source_language=lang)


@pytest.mark.parametrize("a,b,lang", [
    ("바다가 보입니다. >> 좋아요.", "바다가 보입니다", "ko"),
    ("もう始まりました。いいですね。", "もう始まりました", "ja"),
    ("次の目的地はどこですか？", "次の目的地はどこですか?", "ja"),
    ("오늘 정말 아름답네요!", "오늘 정말 아름답네요", "ko"),
])
def test_offset_pair_retains_both_tracks_and_complete_sentence(a, b, lang, tmp_path):
    pair, = union(a, b, lang)
    assert (pair.primary_evidence, pair.secondary_evidence) == (a, b)
    assert pair.secondary_start == ms_to_timestamp(0)
    assert pair.start == ms_to_timestamp(3150)
    assert pair.secondary_coverage == 0.0
    unit = arbitrate_candidates([pair], source_language=lang, data_dir=str(tmp_path))[pair.key]
    assert "offset_pair" in unit.reasons
    assert unit.canonical_source_text.replace(">> ", "") == a.replace(">> ", "")


@pytest.mark.parametrize("a,b", [
    ("오늘 노래를 부른다.", "오늘 노래를 부른다?"),
    ("안 먹고 싶은 사람입니다", "먹고 싶은 사람입니다"),
    ("오늘 300명이 모입니다", "오늘 30명이 모입니다"),
    ("기온이 -15도입니다", "기온이 15도입니다"),
    ("明日の気温は−２度です", "明日の気温は２度です"),
    ("김민지는 이 길로 돌아갑니다", "이 길로 돌아갑니다"),
    ("오늘 달이 보입니다? 정말요?", "오늘 달이 보입니다?"),
    ("오늘 달이 보입니다. 2명입니다", "오늘 달이 보입니다"),
    ("오늘 달이 보입니다. 안 가요", "오늘 달이 보입니다"),
    ("오늘 달이 보입니다. 그래요?", "오늘 달이 보입니다"),
    ("좋아.", "좋아"),
    ("근처에 새 가게가 생겼다", "근처에 새 기계가 생겼다"),
    ("여기서 걷고 싶어요", "여기서 걷고 싶어요 아니"),
    ("마지막 장면이 끝났습니다", "마지막 장면이 끝났습니다만"),
])
def test_unsafe_offset_is_not_collapsed(a, b):
    assert len(union(a, b)) == 2


def test_gap_language_and_same_track():
    text = "이야기가 끝났습니다"
    assert len(union(text, text, start=4501)) == 2
    english, = union("A different response.", "A different response", "en")
    assert not english.secondary_evidence and "whisper_missing" in english.flags
    assert len(build_source_union([cue(1,0,1000,text),cue(2,1200,2400,text)], [], source_language="ko")) == 2


def test_ambiguous_repetition_must_keep_all():
    text = "지금 이 문을 열어"
    rows = build_source_union([cue(1,0,1000,text),cue(2,2500,3800,text)],
                              [cue(3,1200,2400,text)], source_language="ko")
    assert len(rows) == 3


def test_partial_overlap_is_closed_without_losing_distinct_sources():
    rows = union("기분이 매우 좋습니다", "저는 아직 모르겠습니다", start=1800)
    assert len(rows) == 2
    assert rows[0].start < rows[0].end <= rows[1].start < rows[1].end
    assert rows[0].secondary_end == ms_to_timestamp(2000)


def test_overflow_already_covered_by_both_sources_keeps_conflict():
    from pipeline.candidates import SourceCandidate, _pair_offset_singles
    phrase = "바람이 불어올까요?"
    a = SourceCandidate("s", "00:00:00,100", "00:00:03,100", secondary_evidence=phrase,
                        source_language="ko", flags=["primary_missing"])
    b = SourceCandidate("p", "00:00:03,200", "00:00:08,500",
                        primary_evidence="다시 " + phrase, secondary_evidence="이제 " + phrase,
                        source_language="ko", flags=["secondary_missing"])
    paired, = _pair_offset_singles([a,b], "ko")
    assert paired.offset_fragment["text"] == phrase
    assert paired.primary_evidence == "다시 " + phrase
    assert paired.secondary_evidence == "이제 " + phrase
    assert "offset_primary" not in paired.flags
    b.secondary_evidence = "다른 대화입니다"
    assert len(_pair_offset_singles([a,b], "ko")) == 2

def test_equal_start_dual_intervals_keep_contained_evidence_and_one_onset():
    a = cue(1, 0, 1100, "반갑습니다")
    b = cue(2, 0, 2600, "반갑습니다. 오늘 시작합니다.")
    c = cue(3, 3500, 5400, "이것도 좋아요")
    rows = build_source_union([a,b], [c], source_language="ko")
    assert len(rows) == 2
    assert rows[0].primary_evidence == b.text and a.text in rows[0].secondary_evidence
    assert rows[0].start < rows[0].end <= rows[1].start < rows[1].end
