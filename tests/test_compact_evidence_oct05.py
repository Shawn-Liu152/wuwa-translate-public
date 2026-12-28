"""Prompt size is reduced without deleting semantic evidence or resume binding."""
import copy
import json
from pathlib import Path
import pytest

from pipeline.parser.srt_parser import Subtitle
from pipeline.task_evidence import validate_pack, term_evidence_for_cues
from pipeline.translate.context_evidence import build_context_evidence, format_context_evidence
from pipeline.translate.prompt_builder import load_prompt_builder
from pipeline.main import _round_one_evidence_layout


def cue(i, text, start="00:00:01,000", end="00:00:03,000"):
    return Subtitle(i, start, end, text)


@pytest.mark.parametrize("lang,fact,text", [
    ("en", "Mira is a woman.", "Mira is waiting."),
    ("ja", "ミラは女性です。", "ミラが待っている。"),
    ("ko", "미라는 여자입니다.", "미라가 기다려요."),
])
def test_compact_context_retains_every_fact_and_does_not_mutate_local_proof(lang, fact, text):
    rows = [cue(1, fact), cue(2, text)]
    evidence = build_context_evidence([rows[1]], rows, lang)
    original = copy.deepcopy(evidence)
    compact = format_context_evidence(evidence, layout="source-quotes-v1")
    legacy = format_context_evidence(evidence)
    proof = evidence[2]["supported"][0]
    for key in ("kind", "anchor", "value", "source_span", "target_span"):
        assert proof[key] in compact
    assert '"source_id": 1' in compact
    assert "sha256" not in compact
    assert len(compact.encode("utf-8")) < len(legacy.encode("utf-8"))
    assert evidence == original
    assert "source_sha256" in legacy


def test_conflicting_and_unproven_references_survive_compaction():
    rows = [cue(1, "Mira is a woman."), cue(2, "Mira is a man."),
            cue(3, "Mira is waiting."), cue(4, "They are waiting.")]
    evidence = build_context_evidence(rows[2:], rows, "en")
    compact = format_context_evidence(evidence, layout="source-quotes-v1")
    assert "conflicting_context" in compact
    assert "Mira is a woman" in compact and "Mira is a man" in compact
    assert "reference_link_unproven" in compact and "They are waiting." in compact
    assert "unresolved 不得细化" in compact


def test_task_quote_scope_kept_and_hash_and_uri_remain_local():
    rows = [cue(1, "Rover met Hsin."), cue(2, "Rover was elsewhere.", "00:00:20,000", "00:00:23,000")]
    pack = validate_pack({"schema_version": 1, "language": "en", "terms": [{
        "source": "Rover", "target": "漂泊者", "source_quote": "Rover met Hsin.",
        "evidence_quote": "Rover对应漂泊者；这段不要扩展到另一个人。",
        "evidence_uri": "task-local:proof.txt#L1", "confirmed": True,
        "start_ms": 1000, "end_ms": 3000}], "source_patches": []}, rows, "en")
    original = copy.deepcopy(pack)
    builder = load_prompt_builder(str(Path(__file__).resolve().parents[1] / "data"))
    args = dict(all_subs=rows, global_context={"task_evidence": pack})
    compact = builder.build(rows, **args)
    builder.evidence_layout = "audit-json-v1"
    legacy = builder.build(rows, **args)
    assert "[1] Rover = 漂泊者" in compact
    assert "[2] Rover = 漂泊者" not in compact
    assert "Rover对应漂泊者；这段不要扩展到另一个人。" in compact
    assert "sha256" not in compact and "task-local:proof.txt#L1" not in compact
    assert "source_sha256" in legacy and "task-local:proof.txt#L1" in legacy
    assert pack == original
    rows[0].text = "Rover fought Hsin."
    assert term_evidence_for_cues(pack, rows, "en")[1] == []


def test_new_tasks_opt_in_old_resume_does_not_opt_in_and_unknown_rejected(tmp_path):
    path = tmp_path / "manifest.json"
    assert _round_one_evidence_layout(str(path), False, False) == "source-quotes-v1"
    path.write_text(json.dumps({"schema_version": 1, "options": {}}), encoding="utf-8")
    assert _round_one_evidence_layout(str(path), True, False) == "audit-json-v1"
    assert _round_one_evidence_layout(str(path), True, True) == "source-quotes-v1"
    path.write_text(json.dumps({"schema_version": 1, "options": {"prompt_evidence_layout": "unknown"}}), encoding="utf-8")
    with pytest.raises(ValueError):
        _round_one_evidence_layout(str(path), True, False)


def test_actual_resume_reuses_paid_batch_and_legacy_evidence(tmp_path, monkeypatch):
    from pipeline import main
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
            calls.append(([row.id for row in batch], kwargs["prompt_builder"].evidence_layout))
            return [TranslateResult(id=row.id, original=row.text, translated="你好") for row in batch]
    monkeypatch.setattr(main, "create_translator", lambda **_: Translator())
    args = dict(model="test", api_key="synthetic", batch_size=1, dedupe=False, manifest_path=str(path))
    assert main.run_pipeline(str(source), str(output), **args) == 0
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["options"]["prompt_evidence_layout"] == "source-quotes-v1"
    document["options"].pop("prompt_evidence_layout")
    document["batches"]["1"].update(state="failed", results=[])
    path.write_text(json.dumps(document), encoding="utf-8")
    calls.clear()
    assert main.run_pipeline(str(source), str(output), resume=True, **args) == 0
    assert calls == [([2], "audit-json-v1")]
    assert "prompt_evidence_layout" not in json.loads(path.read_text(encoding="utf-8"))["options"]
