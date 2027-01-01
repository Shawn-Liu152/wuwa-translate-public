from pipeline.preprocess.korean_overlap import borrows_next_utterance
from pipeline.preprocess.korean_overlap import remove_timed_rollover


def test_new_long_clause_from_following_speech_is_not_a_valid_reconstruction():
    original = "저는 그렇다고 생각합니다"
    tail = "바닷가에 있는 작은 마을까지 걸어서 가실 분은 손을 들어주세요"
    after = "그 " + tail + " 그리고 기다려요"
    assert borrows_next_utterance(original, original + " " + tail, after)
    assert not borrows_next_utterance(original, original, after)
    assert not borrows_next_utterance(original + " " + tail, original + " " + tail, after)
    assert not borrows_next_utterance(original, original + " 작은 마을까지", after)
    assert not borrows_next_utterance(original, original + " " + tail, after.replace("작은", "큰"))


def test_timed_rollover_requires_independent_continuation_and_previous_emission():
    shared = "우리 함께 먼 바다 너머로 가자"
    continuation = "새로운 마을을 찾아 길을 떠났어요"
    current = shared + " " + continuation
    previous = "얘들아 " + shared
    assert remove_timed_rollover(previous, previous, continuation, current, current, 2100) == continuation
    for prior, emitted, main, second, ms in (
        (previous, previous, continuation, current, 200),
        (previous, previous, continuation, current, 7100),
        (previous, "가자", continuation, current, 2100),
        ("그래", previous, continuation, current, 2100),
        (previous, previous, current, current, 2100),
        (previous, previous, "다른 이야기를 합시다", current, 2100),
        (previous, previous, continuation, "다른 문장", 2100),
        (previous, previous, continuation, current.replace("가자", "가지마"), 2100),
    ):
        assert remove_timed_rollover(prior, emitted, main, second, current, ms) == current


def test_reconstruction_cannot_restore_suppressed_secondary_prefix():
    from pipeline.preprocess.source_arbitration import ArbitratedUnit
    from pipeline.preprocess.source_reconstruction import _evaluate_reconstruction_acceptance

    main = "새로운 마을을 찾아 떠났어요"
    secondary = "우리 함께 먼 바다 너머로 가자 " + main
    row = ArbitratedUnit("k", 4000, 6500, "ko", main, secondary, main,
                         reasons=["timed_secondary_rollover"], source_conflict=True)
    assert _evaluate_reconstruction_acceptance(row, secondary, None, [], []) == (
        "rejected", ["previous_utterance_overlap"]
    )
    assert row.source_conflict and row.secondary_evidence == secondary


def test_ja_spanning_secondary_must_not_duplicate_following_primary(tmp_path):
    from pipeline.candidates import SourceCandidate
    from pipeline.preprocess.source_arbitration import arbitrate_candidates
    from pipeline.preprocess.source_reconstruction import _evaluate_reconstruction_acceptance

    head = "わかります。"
    long = "わかります、続きを明日お話しします。"
    first = SourceCandidate("a", "00:00:01,000", "00:00:02,000", head, long,
                            source_language="ja", secondary_start="00:00:01,020",
                            secondary_end="00:00:04,000", flags=["text_conflict"])
    following = SourceCandidate("b", "00:00:02,000", "00:00:04,000", long,
                                source_language="ja", flags=["secondary_missing"])
    result = arbitrate_candidates([first, following], source_language="ja", data_dir=str(tmp_path))
    unit = result["a"]
    assert unit.canonical_source_text == head and result["b"].canonical_source_text == long
    assert unit.source_conflict and unit.secondary_evidence == long
    assert "timed_secondary_lookahead" in unit.reasons
    assert _evaluate_reconstruction_acceptance(unit, long, None, [], [long]) == (
        "rejected", ["next_utterance_overlap"]
    )


def test_ja_lookahead_requires_timing_and_independent_matching_evidence():
    from dataclasses import replace
    from pipeline.candidates import SourceCandidate
    from pipeline.preprocess.source_arbitration import _ja_timed_lookahead

    head = "わかります。"
    tail = "遠くの海が見えました。"
    first = SourceCandidate("a", "00:00:01,000", "00:00:02,000", head, head + tail,
                            secondary_start="00:00:01,000", secondary_end="00:00:04,000")
    nxt = SourceCandidate("b", "00:00:02,000", "00:00:04,000", tail)
    assert _ja_timed_lookahead(first, head, head + tail, [nxt])
    for current, other in (
        (replace(first, secondary_end="00:00:02,100"), nxt),
        (replace(first, secondary_start=""), nxt),
        (first, replace(nxt, primary_evidence="きれいな空が見えました。")),
        (first, replace(nxt, primary_evidence=tail.replace("ました", "ません"))),
        (first, replace(nxt, secondary_evidence="違う発言です。")),
        (first, replace(nxt, start="00:00:03,500")),
    ):
        assert not _ja_timed_lookahead(current, head, head + tail, [other])
    assert not _ja_timed_lookahead(first, head, head + "別の話。" + tail, [nxt])


def test_ja_long_crossing_preserves_conflict_on_disputed_readings():
    from dataclasses import replace
    from pipeline.candidates import SourceCandidate
    from pipeline.preprocess.source_arbitration import _ja_timed_lookahead

    head = "そちらですね。"
    a = "橋の向こうに小さな建物が見えます。"
    b = "右手には昔の道が残っています。"
    first = SourceCandidate("a", "00:00:00,000", "00:00:01,000", head,
                            secondary_start="00:00:00,100", secondary_end="00:00:06,000")
    nxt = SourceCandidate("b", "00:00:01,200", "00:00:03,000", a)
    last = SourceCandidate("c", "00:00:03,200", "00:00:06,000", b)
    broad = head + a.replace("建物", "小屋") + b
    assert _ja_timed_lookahead(first, head, broad, [nxt, last])
    for altered in (a.replace("ます", "ません"), "3" + a, a + "？", a.replace("建物", "十台"), "まったく別のことです。"):
        assert not _ja_timed_lookahead(first, head, broad, [replace(nxt, primary_evidence=altered), last])
