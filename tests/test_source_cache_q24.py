"""Offline cache contracts. Execute only after copying into q24/c/tests."""
import json
import ast
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from pipeline import long_video


# Fixed q24 bytes only for files changed by q31/q36/q38. These inert fixtures
# reconstruct the already pinned package; they never extend product compatibility.
_Q24_SEALED_PATHS = (
    'pipeline/display_cues.py',
    'pipeline/entity_resolution.py',
    'pipeline/preprocess/music.py',
    'pipeline/translate/prompt_builder.py',
    'pipeline/preprocess/glossary.py',
)


def test_source_signature_is_stable_in_distinct_hash_seed_processes(tmp_path):
    project = tmp_path / 'synthetic-project'
    (project / 'pipeline').mkdir(parents=True)
    (project / 'pipeline/one.py').write_text('SYNTHETIC = 1\n', encoding='utf-8')
    primary, secondary = tmp_path / 'p.srt', tmp_path / 's.srt'
    primary.write_text('synthetic', encoding='utf-8')
    secondary.write_text('', encoding='utf-8')
    candidate = Path(__file__).resolve().parents[1]
    script = tmp_path / 'signature.py'
    script.write_text(
        'import sys\nfrom pathlib import Path\n'
        f'sys.path.insert(0, {str(candidate)!r})\n'
        'from pipeline import long_video as module\n'
        f'module.PROJECT_ROOT = Path({str(project)!r})\n'
        f'module.Config.DATA_DIR = {str(tmp_path / "config-data")!r}\n'
        f'print(module._union_cache_fingerprint({str(primary)!r}, {str(secondary)!r}, "en", {str(tmp_path / "job-data")!r}))\n',
        encoding='utf-8')
    values = []
    for seed in ('1', '2', '3', '4'):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('PYTHON')}
        env['PYTHONHASHSEED'] = seed
        result = subprocess.run([sys.executable, '-s', '-B', '-X', 'utf8', str(script)],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15, check=True)
        values.append(result.stdout.strip())
    assert len(set(values)) == 1, 'Identical source files cannot depend on process hash randomization'


def test_new_preparation_records_fingerprint_algorithm(tmp_path):
    primary, secondary, union = [tmp_path / name for name in ('p.srt', 's.srt', 'u.srt')]
    primary.write_text('1\n00:00:00,000 --> 00:00:02,000\nA complete sentence.\n', encoding='utf-8')
    secondary.write_text('', encoding='utf-8')
    long_video._write_union(str(primary), str(secondary), str(union), data_dir=str(tmp_path / 'data'))
    cached = json.loads(Path(str(union) + '.prepare-cache.json').read_text(encoding='utf-8'))
    assert cached['fingerprint_algorithm'] == 'ordered-full-inputs-v2'


@pytest.fixture
def legacy_paid(tmp_path, monkeypatch):
    from tests.test_source_freeze_q21 import _fixture
    candidate = Path(__file__).resolve().parents[1]
    project = tmp_path / 'installed'
    sealed_fixture = os.environ.get('VALIDATION_SEALED_LEGACY')
    source_tree = Path(sealed_fixture) if sealed_fixture else candidate
    for source in (source_tree / 'pipeline').rglob('*.py'):
        target = project / source.relative_to(source_tree)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    release = json.loads((candidate / 'resources/source_cache_compat/current-release.json')
                         .read_text(encoding='utf-8'))
    expected = release['current_pipeline_sha256']
    assert len(expected) == 63
    fixtures = candidate / 'tests/fixtures/source_cache_q24'
    assert {p.relative_to(fixtures).as_posix() for p in fixtures.rglob('*.fixture')} == {
        rel + '.fixture' for rel in _Q24_SEALED_PATHS}
    for rel in _Q24_SEALED_PATHS:
        data = (fixtures / (rel + '.fixture')).read_bytes()
        assert hashlib.sha256(data).hexdigest() == expected[rel], rel
        (project / rel).write_bytes(data)
    actual = {p.relative_to(project).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in (project / 'pipeline').rglob('*.py')}
    if not sealed_fixture and actual != expected:
        pytest.skip('requires VALIDATION_SEALED_LEGACY external q24 fixture tree')
    assert actual == expected, 'The positive fixture must match all 63 pinned files exactly'
    resource = candidate / 'resources/source_cache_compat'
    assert resource.is_dir(), 'Seal the trusted compatibility resources before this contract'
    shutil.copytree(resource, project / 'resources/source_cache_compat')
    support = project / 'tools/source_cache_compat.py'
    support.parent.mkdir(parents=True)
    shutil.copyfile(candidate / 'tools/source_cache_compat.py', support)
    original_fingerprint = long_video._union_cache_fingerprint
    primary, secondary, output, paths = _fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(long_video, '_union_cache_fingerprint', original_fingerprint)
    monkeypatch.setattr(long_video, 'PROJECT_ROOT', project)
    monkeypatch.setattr(long_video.Config, 'DATA_DIR', str(tmp_path / 'configuration'))
    baseline = json.loads((project / 'resources/source_cache_compat/q23/baseline.json').read_text(encoding='utf-8'))
    source = project / 'resources/source_cache_compat/q23/source/pipeline/long_video.py'
    node = next(n for n in ast.parse(source.read_text(encoding='utf-8')).body
                if isinstance(n, ast.FunctionDef) and n.name == '_union_cache_fingerprint')
    def old_sha(path):
        path = Path(path)
        if path.is_relative_to(project / 'pipeline'):
            return baseline['pipeline_sha256'][path.relative_to(project).as_posix()]
        return hashlib.sha256(path.read_bytes()).hexdigest()
    namespace = dict(Path=Path, hashlib=hashlib, json=json, PROJECT_ROOT=project,
                     Config=SimpleNamespace(DATA_DIR=long_video.Config.DATA_DIR), file_sha256=old_sha)
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<sealed-q23-fingerprint-only>', 'exec'), namespace)
    cache_path = Path(paths['union'] + '.prepare-cache.json')
    cache = json.loads(cache_path.read_text(encoding='utf-8'))
    cache['fingerprint'] = namespace['_union_cache_fingerprint'](str(primary),str(secondary),'en')
    cache_path.write_text(json.dumps(cache),encoding='utf-8')
    return project, primary, secondary, output, paths, cache_path


def test_known_q23_paid_cache_reuses_frozen_bytes(legacy_paid, monkeypatch):
    project, primary, secondary, output, paths, cache_path = legacy_paid
    before = {p: p.read_bytes() for p in primary.parent.iterdir() if p.is_file()}
    proof = long_video._validate_paid_source_resume(paths,str(primary),str(secondary),'en')
    assert proof
    def forbidden(*a, **kw):
        pytest.fail('A known paid source must not be rebuilt')
    monkeypatch.setattr(long_video,'build_source_union',forbidden)
    restored=long_video._write_union(str(primary),str(secondary),paths['union'],
        display_map_path=paths['display_map'],resume=True,frozen_paid_source=proof)
    assert restored == ([],1,0)
    assert before == {p:p.read_bytes() for p in primary.parent.iterdir() if p.is_file()}


@pytest.mark.parametrize('replacement', [*_Q24_SEALED_PATHS, 'all'])
def test_q31_code_is_outside_sealed_legacy_compatibility(legacy_paid, replacement):
    project, primary, secondary, output, paths, cache_path = legacy_paid
    candidate = Path(__file__).resolve().parents[1]
    selected = _Q24_SEALED_PATHS if replacement == 'all' else (replacement,)
    before = {p: p.read_bytes() for p in primary.parent.iterdir() if p.is_file()}
    for rel in selected:
        current = (candidate / rel).read_bytes()
        assert current != (project / rel).read_bytes(), 'Negative case must change sealed bytes'
        (project / rel).write_bytes(current)
    with pytest.raises(ValueError, match='冻结'):
        long_video._validate_paid_source_resume(paths, str(primary), str(secondary), 'en')
    assert before == {p: p.read_bytes() for p in primary.parent.iterdir() if p.is_file()}


@pytest.mark.parametrize('damage',['input','data','current_code','extra_code','verifier_code','baseline_resource','union','unknown_algorithm'])
def test_legacy_compatibility_does_not_hide_changed_inputs_or_code(legacy_paid,damage):
    project, primary, secondary, output, paths, cache_path=legacy_paid
    if damage=='input':primary.write_text('changed',encoding='utf-8')
    elif damage=='data':
        path=Path(long_video.Config.DATA_DIR)/'alias.json';path.parent.mkdir();path.write_text('{}',encoding='utf-8')
    elif damage=='current_code':(project/'pipeline/main.py').write_text('changed',encoding='utf-8')
    elif damage=='extra_code':(project/'pipeline/injected.py').write_text('EXTRA = 1',encoding='utf-8')
    elif damage=='verifier_code':
        helper=project/'tools/source_cache_compat.py'
        helper.write_text(helper.read_text(encoding='utf-8')+'\n# changed\n',encoding='utf-8')
    elif damage=='baseline_resource':(project/'resources/source_cache_compat/q23/baseline.json').write_text('{}',encoding='utf-8')
    elif damage=='union':Path(paths['union']).write_text('changed',encoding='utf-8')
    else:
        value=json.loads(cache_path.read_text(encoding='utf-8'));value['fingerprint_algorithm']='future'
        cache_path.write_text(json.dumps(value),encoding='utf-8')
    before={p:p.read_bytes() for p in primary.parent.iterdir() if p.is_file()}
    with pytest.raises(ValueError,match='冻结'):
        long_video._validate_paid_source_resume(paths,str(primary),str(secondary),'en')
    assert before=={p:p.read_bytes() for p in primary.parent.iterdir() if p.is_file()}


def test_compatibility_proof_is_bound_to_exact_cache_bytes(legacy_paid,monkeypatch):
    project, primary, secondary, output, paths, cache_path=legacy_paid
    proof=long_video._validate_paid_source_resume(paths,str(primary),str(secondary),'en')
    value=json.loads(cache_path.read_text(encoding='utf-8'));value['preparation_seconds']=999
    cache_path.write_text(json.dumps(value),encoding='utf-8')
    before={p:p.read_bytes() for p in primary.parent.iterdir() if p.is_file()}
    with pytest.raises(ValueError,match='冻结'):
        long_video._write_union(str(primary),str(secondary),paths['union'],
            display_map_path=paths['display_map'],resume=True,frozen_paid_source=proof)
    assert before=={p:p.read_bytes() for p in primary.parent.iterdir() if p.is_file()}


@pytest.mark.parametrize('damage',['cache_metadata','paid_input','new_r2_part'])
def test_actual_resume_entry_keeps_full_recovery_proof(legacy_paid,monkeypatch,damage):
    from pipeline import main, media_timeline
    project,primary,secondary,output,paths,cache_path=legacy_paid
    actual=long_video._validate_paid_source_resume
    after={}
    def guard_then_change(*args,**kwargs):
        proof=actual(*args,**kwargs)
        if damage=='cache_metadata':
            doc=json.loads(cache_path.read_text(encoding='utf-8'));doc['preparation_seconds']=999
            cache_path.write_text(json.dumps(doc),encoding='utf-8')
        elif damage=='paid_input':
            path=Path(paths['translation_input']);body=path.read_bytes()
            path.write_bytes(body.replace(b'\r\n',b'\n') if b'\r\n' in body else body.replace(b'\n',b'\r\n'))
        else:
            Path(paths['round2_manifest']+'.part-7').write_text('{}',encoding='utf-8')
        after.update({p:p.read_bytes() for p in primary.parent.iterdir() if p.is_file()})
        return proof
    def forbidden(*a,**kw):
        pytest.fail('Changed paid source reached translation')
    monkeypatch.setattr(long_video,'_validate_paid_source_resume',guard_then_change)
    monkeypatch.setattr(main,'run_pipeline',forbidden)
    monkeypatch.setattr(media_timeline,'probe_media_duration_ms',lambda _:None)
    with pytest.raises(ValueError,match='冻结'):
        long_video.run_long_video(str(primary),str(secondary),output,
            model='synthetic',api_key='synthetic',batch_size=1,game='synthetic',resume=True)
    assert after=={p:p.read_bytes() for p in primary.parent.iterdir() if p.is_file()}


def test_task_cannot_reseal_an_unknown_current_package(legacy_paid):
    project,primary,secondary,output,paths,cache_path=legacy_paid
    extra=project/'pipeline/unreviewed.py';extra.write_text('CHANGED = 1',encoding='utf-8')
    pair_path=project/'resources/source_cache_compat/current-release.json'
    pair=json.loads(pair_path.read_text(encoding='utf-8'))
    pair['current_pipeline_sha256']['pipeline/unreviewed.py']=hashlib.sha256(extra.read_bytes()).hexdigest()
    pair_path.write_text(json.dumps(pair),encoding='utf-8')
    with pytest.raises(ValueError,match='冻结'):
        long_video._validate_paid_source_resume(paths,str(primary),str(secondary),'en')


def test_actual_candidate_pipeline_rejects_legacy_paid_cache(legacy_paid):
    project, primary, secondary, _output, paths, _cache = legacy_paid
    candidate = Path(__file__).resolve().parents[1]
    actual = (candidate / 'pipeline/long_video.py').read_bytes()
    staged = project / 'pipeline/long_video.py'
    assert actual != staged.read_bytes()
    staged.write_bytes(actual)
    before = {path: path.read_bytes() for path in primary.parent.iterdir() if path.is_file()}
    with pytest.raises(ValueError, match='冻结'):
        long_video._validate_paid_source_resume(paths, str(primary), str(secondary), 'en')
    assert before == {path: path.read_bytes() for path in primary.parent.iterdir() if path.is_file()}


def test_cache_read_is_compared_with_proof_after_initial_check(legacy_paid,monkeypatch):
    from tools.source_cache_compat import FrozenSourceProof
    project,primary,secondary,output,paths,cache_path=legacy_paid
    proof=long_video._validate_paid_source_resume(paths,str(primary),str(secondary),'en')
    actual=FrozenSourceProof.validate;called=[]
    def validate_then_change(self):
        actual(self)
        if not called:
            called.append(1)
            doc=json.loads(cache_path.read_text(encoding='utf-8'));doc['preparation_seconds']=999
            cache_path.write_text(json.dumps(doc),encoding='utf-8')
    monkeypatch.setattr(FrozenSourceProof,'validate',validate_then_change)
    with pytest.raises(ValueError,match='冻结'):
        long_video._write_union(str(primary),str(secondary),paths['union'],
            display_map_path=paths['display_map'],resume=True,frozen_paid_source=proof)


@pytest.mark.parametrize('batch_state', ['running','failed','success','empty'])
def test_uncertain_dispatch_history_cannot_rebuild_paid_source(tmp_path, monkeypatch, batch_state):
    from tests.test_source_freeze_q21 import _fixture
    primary,secondary,output,paths = _fixture(tmp_path,monkeypatch,paid=False)
    path=Path(paths['round1_manifest']);doc=json.loads(path.read_text(encoding='utf-8'))
    doc['batches']={} if batch_state=='empty' else {'0':{'state':batch_state,'results':[]}}
    path.write_text(json.dumps(doc),encoding='utf-8')
    monkeypatch.setattr(long_video,'_union_cache_fingerprint',lambda *a,**kw:'changed')
    before={p:p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    with pytest.raises(ValueError,match='冻结'):
        long_video._validate_paid_source_resume(paths,str(primary),str(secondary),'en')
    assert before=={p:p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
