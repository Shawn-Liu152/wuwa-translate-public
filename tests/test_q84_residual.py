import json
import pytest

from pipeline import main
from pipeline.postprocess.validate import check_english_residual
from pipeline.risk_queue import _has_english_residue
from tests.test_retry_policy_q21 import _setup


@pytest.mark.parametrize("token", "DDoS PV MV CG DLC RPG ARPG CV OP ED QTE HUD VFX RNG DOT CC PVE MMO SRT MP4 HDR".split())
def test_technical_literal(token):
    assert not _has_english_residue("这个 " + token + " 很好")
    assert not check_english_residual("这个 " + token + " 很好")[0]


@pytest.mark.parametrize("token", ["Dot", "dot", "Joe", "JOE", "future bass", "QTER", "FREE", "May"])
def test_no_blanket_capital_exemption(token):
    assert _has_english_residue("这个" + token + "很好", include_attached=True)


@pytest.mark.parametrize("source,attempts,expected", [
    ("That is future bass.", ["这是 future bass", "这个是 bass future", "其他"], 2),
    ("That is future bass.", ["这是 future bass", "这是 bass", "这是音乐"], 3),
    ("I heard Joe today.", ["刚听到 Joe", "应该保留提示"], 1),
    ("I heard Joey today.", ["听到 Joe", "听到了"], 2),
    ("It is a DDoS.", ["这是 DDoS"], 1),
])
def test_retry_convergence(tmp_path, monkeypatch, source, attempts, expected):
    src, out, manifest, calls, args = _setup(tmp_path, monkeypatch, source, [], attempts)
    assert main.run_pipeline(str(src), str(out), **args) == 0
    assert len(calls) == expected
    doc = json.loads(manifest.read_text(encoding="utf8"))
    if source == "That is future bass." and expected == 2:
        assert any(e["kind"] == "residual_converged" and e["detail"]["review_required"]
                   for e in doc["batches"]["0"]["validation_events"])


def test_confirmed_term_still_retries(tmp_path, monkeypatch):
    src, out, manifest, calls, args = _setup(tmp_path, monkeypatch, "Joe runs.",
        [("Joe","乔","character")], ["Joe 跑了","Joe 跑了","乔跑了"])
    assert main.run_pipeline(str(src), str(out), **args) == 0
    assert len(calls) == 3

@pytest.mark.parametrize("text", ["Joe", "future bass", "Unknown."])
def test_latin_only_convergence_still_requires_review(text):
    assert _has_english_residue(text, include_attached=True)
    assert not _has_english_residue(text, allowed_phrases=[text], include_attached=True)
    assert not _has_english_residue("DDoS", include_attached=True)
