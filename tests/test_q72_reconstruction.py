"""Round-one inputs must remain bound to the accepted reconstruction."""
import hashlib
import json
from pathlib import Path

import pytest

from pipeline import long_video as lv, main
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt
from pipeline.preprocess import source_reconstruction as sr
from pipeline.translate import llm


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _setup(tmp_path, monkeypatch, lang, accepted=True):
    src = str(tmp_path / 'source.srt')
    out = str(tmp_path / 'final.zh.srt')
    paths = lv._stage_paths(out, lang)
    original = 'わかりました' if lang == 'ja' else '안녕하세요'
    save_srt(src, [Subtitle(1, '00:00:00,000', '00:00:02,000', original)])
    calls = []

    def reconstruct(units, candidates, **kwargs):
        calls.append('reconstruct')
        unit, = units.values()
        entry = dict(unit_id=unit.key, start_ms=unit.start_ms, end_ms=unit.end_ms,
                     acceptance='accepted' if accepted else 'unresolved',
                     reconstruction_status='called_resolved' if accepted else 'called_unresolved',
                     reconstructed_text=original + '!' if accepted else '', applied=False)
        path = kwargs['trace_path']
        lv._atomic_json(path, dict(summary=dict(source_language=lang), entries=[entry]))
        return {unit.key: dict(text=entry['reconstructed_text'], acceptance=entry['acceptance'])}

    def round_one(path, output, **kwargs):
        assert parse_srt(path)[0].text == original + ('!' if accepted else '')
        if kwargs['resume']:
            assert _digest(path) == json.loads(Path(paths['round1_manifest']).read_text())['input']['sha256']
        else:
            calls.append('dispatch')
            lv._atomic_json(paths['round1_manifest'], dict(
                schema_version=1, options={}, input={'sha256': _digest(path)},
                batches={'1': dict(state='running', attempts=1)}))
        return 7  # Simulate interruption after the first recorded request.

    monkeypatch.setattr(sr, 'should_reconstruct', lambda unit: True)
    monkeypatch.setattr(sr, 'reconstruct_sources', reconstruct)
    monkeypatch.setattr(llm, 'OpenAICompatibleTranslator', lambda **kw: object())
    monkeypatch.setattr(main, 'run_pipeline', round_one)

    def run(resume):
        return lv.run_long_video(src, src, out, 'offline', '', 1, 'wuwa', resume,
                                 source_language=lang, data_dir='data')
    return paths, calls, run, src


@pytest.mark.parametrize('language', ['ja', 'ko'])
@pytest.mark.parametrize('accepted', [True, False])
def test_resume_bound_reconstruction(tmp_path, monkeypatch, language, accepted):
    paths, calls, run, src = _setup(tmp_path, monkeypatch, language, accepted)
    assert run(False) == 7
    assert run(True) == 7
    assert calls == ['reconstruct', 'dispatch']
    snapshot = Path(paths['union'] + '.before-reconstruction.srt')
    assert snapshot.read_bytes() == Path(src).read_bytes()
    assert (snapshot.read_bytes() != Path(paths['union']).read_bytes()) is accepted


@pytest.mark.parametrize('damage', ['source', 'before', 'trace', 'union', 'cache', 'part', 'manifest'])
def test_reject_damaged_snapshot_without_writes(tmp_path, monkeypatch, damage):
    paths, calls, run, src = _setup(tmp_path, monkeypatch, 'ko')
    run(False)
    union = paths['union']
    if damage == 'source':
        Path(src).write_bytes(b'changed')
    elif damage == 'before':
        Path(union + '.before-reconstruction.srt').unlink()
    elif damage == 'trace':
        Path(paths['reconstruction_trace']).write_bytes(b'{}')
    elif damage == 'union':
        Path(union).write_bytes(b'changed')
    elif damage == 'cache':
        path = Path(union + '.prepare-cache.json')
        cache = json.loads(path.read_bytes())
        cache['candidates'][0]['primary_evidence'] = 'changed'
        lv._atomic_json(str(path), cache)
    elif damage == 'part':
        Path(paths['round2_manifest'] + '.part-1').write_bytes(b'{}')
    else:
        Path(paths['round1_manifest']).unlink()

    def snapshot():
        return {p.name: (_digest(p), p.stat().st_mtime_ns) for p in tmp_path.iterdir() if p.is_file()}
    before = snapshot()
    with pytest.raises(ValueError, match='冻结'):
        run(True)
    assert before == snapshot()
    assert calls == ['reconstruct', 'dispatch']


@pytest.mark.parametrize('point', ['pending', 'backup', 'trace', 'canonical', 'commit'])
def test_interrupted_publication_never_dispatches(tmp_path, monkeypatch, point):
    from pipeline import reconstruction_binding as binding

    paths, calls, run, src = _setup(tmp_path, monkeypatch, 'ja')
    union = paths['union']
    replace = binding.os.replace
    writes = {}

    def interrupt(source, dest):
        name = str(dest)
        writes[name] = writes.get(name, 0) + 1
        trace = paths['reconstruction_trace']
        if (name, writes[name]) == {
            'pending': (trace, 1), 'backup': (union + '.before-reconstruction.srt', 1),
            'trace': (trace, 2), 'canonical': (union, 2),
            'commit': (union + '.prepare-cache.json', 2),
        }[point]:
            raise OSError('simulated storage interruption')
        return replace(source, dest)

    with monkeypatch.context() as patch:
        patch.setattr(binding.os, 'replace', interrupt)
        with pytest.raises(OSError, match='interruption'):
            run(False)
    if point != 'pending':
        with pytest.raises(ValueError, match='冻结'):
            run(True)
    assert 'dispatch' not in calls
    assert calls.count('reconstruct') <= 1


@pytest.mark.parametrize('fail', [True, False])
def test_reconstruction_closes_owned_translator(tmp_path, monkeypatch, fail):
    _, _, run, _ = _setup(tmp_path, monkeypatch, 'ja')
    closed = []

    class Translator:
        def close(self):
            closed.append(True)

    monkeypatch.setattr(llm, 'OpenAICompatibleTranslator', lambda **kw: Translator())
    if fail:
        def failed(*args, **kwargs):
            raise RuntimeError('offline reconstruction failure')
        monkeypatch.setattr(sr, 'reconstruct_sources', failed)
        with pytest.raises(RuntimeError, match='offline reconstruction'):
            run(False)
    else:
        assert run(False) == 7
    assert closed == [True]
