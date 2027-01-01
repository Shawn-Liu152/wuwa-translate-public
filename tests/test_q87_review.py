from types import SimpleNamespace

from pipeline.preprocess.korean_overlap import annotate_listening_hints


def card(i, primary, canonical, secondary, terms=None):
    return SimpleNamespace(
        subtitle_id=i, primary_evidence=primary, source_text=canonical,
        secondary_evidence=secondary, term_hints=terms, review_required=True,
        reasons=["unknown_entity:별린은"], semantic_evidence=[], needs_audio_evidence=False,
    )


def sample():
    return [
        card(7, "별린도 가고 별린은 돌아왔어", "별린도 가고 별린은 돌아왔어", "돌아왔어"),
        card(8, "별린과 함께", "별림과 함께", "별림과 함께", {"별림": "星林"}),
        card(9, "별린이 먼저", "별림이 먼저", "별림이 먼저", {"별림": "星林"}),
    ]


def test_listening_hint_is_read_only_and_idempotent():
    rows = sample()
    target = rows[0]
    for _ in range(2):
        annotate_listening_hints(rows, {"별림": "星林"})
    assert target.needs_audio_evidence and target.review_required
    assert target.source_text == target.primary_evidence and not target.term_hints
    assert target.reasons == ["unknown_entity:별린은"]
    assert len(target.semantic_evidence) == 1
    hint = target.semantic_evidence[0]
    assert hint["source_span"] == "별린" and hint["source_ids"] == [8, 9]
    assert "复听" in hint["explanation"] and "星林" in hint["explanation"]


def test_listening_hint_requires_two_independent_corroborations():
    for mode in ("once", "same_id", "no_audio", "ambiguous", "known", "compound",
                 "not_required", "different_context", "source_disagrees"):
        rows = sample()
        target = rows[0]
        glossary = {"별림": "星林"}
        if mode == "once":
            rows.pop()
        elif mode == "same_id":
            rows[2].subtitle_id = 8
        elif mode == "no_audio":
            rows[2].secondary_evidence = ""
        elif mode == "ambiguous":
            glossary["별진"] = "星辰"
            rows.append(card(10, "별린이 먼저", "별진이 먼저", "별진이 먼저", {"별진": "星辰"}))
        elif mode == "known":
            glossary["별린"] = "另一个词"
        elif mode == "compound":
            target.source_text = "별린도시와 별린도시로"
        elif mode == "not_required":
            target.review_required = False
        elif mode == "different_context":
            rows[2].subtitle_id = 200
        else:
            target.source_text = "다른 문장"
        annotate_listening_hints(rows, glossary)
        assert not target.semantic_evidence and not target.needs_audio_evidence, mode
