"""UNRUN q24 contract draft. Copy into an isolated candidate tests directory.

Proposed API: PromptBuilder.tm_match_policy, main._round_one_tm_policy.
No network, real jobs or shared TM. Do not run pytest in the formal checkout.
"""
import json

import pytest

from pipeline.parser.srt_parser import Subtitle
from pipeline.translate.prompt_builder import PromptBuilder


CURRENT = "exact-cue-v1"
LEGACY = "legacy-batch-substring-v1"
HEADING = "【已人工批准的历史译法】"


def cues(*texts):
    return [Subtitle(i, "00:00:00,000", "00:00:04,000", text)
            for i, text in enumerate(texts, 1)]


def memory(source="Open the door.", **overrides):
    return {"approved": True, "source": source, "final": "开门", **overrides}


def builder(tmp_path, language="en", policy=CURRENT):
    path = tmp_path / (language + "-prompt.txt")
    path.write_text("{subtitles}", encoding="utf-8")
    result = PromptBuilder(str(path), source_language=language)
    result.tm_match_policy = policy
    return result


@pytest.mark.parametrize("texts", [
    ["Do not open the door."], ["Open", "the door."],
    ["Please open the door."], ["Open the door. Later."], ["Open the door!"],
])
def test_direct_memory_rejects_changed_or_cross_cue_sentence(tmp_path, texts):
    assert HEADING not in builder(tmp_path)._format_translation_memory(
        cues(*texts), [memory()])


@pytest.mark.parametrize("source,text", [
    ("art", "party"), ("Len", "Lenny"), ("open", "reopen"),
    ("door", "doorway"), ("door", "doors"), ("door", "the door"),
])
def test_no_word_or_phrase_substring_direct_reuse(tmp_path, source, text):
    assert HEADING not in builder(tmp_path)._format_translation_memory(
        cues(text), [memory(source)])


@pytest.mark.parametrize("texts", [
    ["Open the door."], ["OPEN THE DOOR."], ["Ｏｐｅｎ the door."],
    [" Open\n the   door. "], ["Unrelated.", "Open the door."],
])
def test_direct_memory_accepts_whole_cue_under_documented_normalization(tmp_path, texts):
    section = builder(tmp_path)._format_translation_memory(cues(*texts), [memory()])
    assert HEADING in section
    assert "Open the door. = 开门" in section


@pytest.mark.parametrize("entry", [
    memory(approved=False), memory(source=""), memory(source="  \n"),
    memory(final=""), memory(final="  "),
    memory(source="Do not open the door.", source_normalized="open the door."),
])
def test_unapproved_empty_or_forged_normalized_source_cannot_directly_apply(tmp_path, entry):
    assert HEADING not in builder(tmp_path)._format_translation_memory(
        cues("Open the door."), [entry])


@pytest.mark.parametrize("language,source,positive,negative,split", [
    ("ja", "扉を開けて。", "扉を開けて。", "扉を開けて。と言わないで", ["扉を", "開けて。"]),
    ("ko", "문을 열어 줘.", "문을  열어 줘.", "문을 열어 줘.라고 말하지 마", ["문을", "열어 줘."]),
])
def test_ja_ko_exact_cue_without_english_tokenization(tmp_path, language, source, positive, negative, split):
    instance = builder(tmp_path, language)
    entry = memory(source)
    assert HEADING in instance._format_translation_memory(cues(positive), [entry])
    assert HEADING not in instance._format_translation_memory(cues(negative), [entry])
    assert HEADING not in instance._format_translation_memory(cues(*split), [entry])


@pytest.mark.parametrize("language,text,source", [
    ("en", "This character is broken right now", "This character is broken"),
    ("ja", "エイメスは時間を巻き戻した", "エイメスが時間を巻き戻す"),
    ("ko", "스트라이더 게이트를 열었어", "스트라이더 게이트가 열렸다"),
])
def test_few_shot_is_preserved_as_advisory_language_specific_retrieval(tmp_path, language, text, source):
    instance = builder(tmp_path, language)
    entries = [memory(source)]
    current = instance.few_shot_diagnostics(cues(text), entries)
    instance.tm_match_policy = LEGACY
    assert instance.few_shot_diagnostics(cues(text), entries) == current
    assert current["selected_count"] == 1


@pytest.mark.parametrize("texts", [["Do not open the door."], ["Open", "the door."]])
def test_legacy_missing_policy_keeps_historical_bad_match_for_pending_old_tasks(tmp_path, texts):
    section = builder(tmp_path, policy=LEGACY)._format_translation_memory(cues(*texts), [memory()])
    assert HEADING in section
    assert "  Open the door. = 开门\n  仅在同语言原文完全一致时沿用，不得类推到相似句。" in section


def test_builder_rejects_unknown_policy_even_without_memory(tmp_path):
    with pytest.raises(ValueError):
        builder(tmp_path, policy="future").build(cues("Hello."))


def test_policy_selection_is_explicit_and_does_not_rewrite_old_manifest(tmp_path):
    from pipeline import main
    path = tmp_path / "manifest.json"
    assert main._round_one_tm_policy(str(path), False, False) == CURRENT
    path.write_text(json.dumps({"schema_version": 1, "options": {}}), encoding="utf-8")
    before = path.read_bytes()
    assert main._round_one_tm_policy(str(path), True, False) == LEGACY
    assert path.read_bytes() == before
    assert main._round_one_tm_policy(str(path), True, True) == CURRENT
    for value in (CURRENT, LEGACY):
        path.write_text(json.dumps({"schema_version": 1, "options": {"tm_match_policy": value}}), encoding="utf-8")
        assert main._round_one_tm_policy(str(path), True, False) == value


@pytest.mark.parametrize("value", ["future", "", None, 1, [], {}])
def test_unknown_policy_is_rejected_on_resume(tmp_path, value):
    from pipeline import main
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"schema_version": 1, "options": {"tm_match_policy": value}}), encoding="utf-8")
    with pytest.raises(ValueError):
        main._round_one_tm_policy(str(path), True, False)


@pytest.mark.parametrize("prior,new", [({}, {"tm_match_policy": CURRENT}),
    ({"tm_match_policy": CURRENT}, {}),
    ({"tm_match_policy": LEGACY}, {"tm_match_policy": CURRENT})])
def test_rebase_cannot_cross_tm_strategy(tmp_path, prior, new):
    from pipeline import main
    source = tmp_path / "source.srt"
    source.write_text("synthetic", encoding="utf-8")
    with pytest.raises(ValueError):
        main._rebase_round_one_manifest({"options": prior}, str(source), new, [], [])


def _pipeline_fixture(tmp_path, monkeypatch):
    from pipeline import main
    from pipeline.translate.prompt_builder import load_prompt_builder
    from pipeline.translate.llm import TranslateResult
    from tests.test_cancellation import _minimal_pipeline
    _minimal_pipeline(monkeypatch)
    monkeypatch.setattr(main, "load_prompt_builder", load_prompt_builder)
    source, output, path = [tmp_path / name for name in ("source.srt", "output.srt", "manifest.json")]
    source.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello there.\n\n"
                      "2\n00:00:01,000 --> 00:00:02,000\nGoodbye now.\n", encoding="utf-8")
    calls = []
    class Translator:
        def translate(self, batch, **kwargs):
            calls.append(([row.id for row in batch], kwargs["prompt_builder"].tm_match_policy))
            return [TranslateResult(id=row.id, original=row.text, translated="你好") for row in batch]
    monkeypatch.setattr(main, "create_translator", lambda **_: Translator())
    args = dict(model="test", api_key="synthetic", batch_size=1, dedupe=False, manifest_path=str(path))
    assert main.run_pipeline(str(source), str(output), **args) == 0
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["options"]["tm_match_policy"] == CURRENT
    return main, source, output, path, args, calls, document


def test_old_successful_manifest_has_zero_preflight_and_translation_requests(tmp_path, monkeypatch):
    main, source, output, path, args, calls, document = _pipeline_fixture(tmp_path, monkeypatch)
    document["options"].pop("tm_match_policy")
    path.write_text(json.dumps(document), encoding="utf-8")
    before_source, before_output = source.read_bytes(), output.read_bytes()
    before_results = [document["batches"][str(i)]["results"] for i in range(2)]
    calls.clear()
    class NoRequests:
        def preflight(self):
            raise AssertionError("complete old checkpoint must not preflight")
        def translate(self, *_args, **_kwargs):
            raise AssertionError("complete old checkpoint must not translate")
    monkeypatch.setattr(main, "create_translator", lambda **_: NoRequests())
    assert main.run_pipeline(str(source), str(output), resume=True, **args) == 0
    restored = json.loads(path.read_text(encoding="utf-8"))
    assert "tm_match_policy" not in restored["options"]
    assert source.read_bytes() == before_source
    assert output.read_bytes() == before_output
    assert [restored["batches"][str(i)]["results"] for i in range(2)] == before_results
    assert calls == []


def test_old_partial_resume_only_translates_failed_batch_with_legacy_policy(tmp_path, monkeypatch):
    main, source, output, path, args, calls, document = _pipeline_fixture(tmp_path, monkeypatch)
    document["options"].pop("tm_match_policy")
    document["batches"]["1"].update(state="failed", results=[])
    first_paid_results = document["batches"]["0"]["results"]
    path.write_text(json.dumps(document), encoding="utf-8")
    calls.clear()
    assert main.run_pipeline(str(source), str(output), resume=True, **args) == 0
    restored = json.loads(path.read_text(encoding="utf-8"))
    assert calls == [([2], LEGACY)]
    assert restored["batches"]["0"]["results"] == first_paid_results
    assert "tm_match_policy" not in restored["options"]
