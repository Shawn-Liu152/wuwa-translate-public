"""Read-only compatibility for one sealed q23 -> q24 source-cache pair.

No task-supplied release names, old code paths, migrations or cache rewrites.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import itertools
import json
from pathlib import Path, PurePosixPath
import re


ALGORITHM = 'ordered-full-inputs-v2'
_BASELINE_SHA256 = 'f5132f2062d131a26ae699b38e27a50fea5a11a01eb3ab64329f67e9c10a1384'
RELEASE_MANIFEST_SHA256 = '4d45b39dce220afbc6fc00f81d3eacdb8f0b811b3a9625f06edd0ea8cedfcadf'
_FROZEN = '付费任务的源输入已冻结，恢复证明已变化；请用原快照续跑，或新建任务。'


def digest(path):
    path = Path(path)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def data_names(language):
    return ('asr_corrections.json', 'asr_corrections_en.json', 'glossary.db',
        'glossary.db-wal', 'alias.json', f'{language}_person_terms.json',
        'translation_memory.json', 'translation_memory.csv', 'contextual_term_senses.json')


def pipeline_files(root):
    root = Path(root).resolve()
    result = {}
    for path in (root / 'pipeline').rglob('*.py'):
        if path.is_symlink():
            raise ValueError('Untrusted source layout')
        path.resolve().relative_to(root)
        result[path.relative_to(root).as_posix()] = digest(path)
    return result


def _valid_map(value):
    if not isinstance(value, dict) or not value:
        return False
    return all(isinstance(name, str) and not PurePosixPath(name).is_absolute()
        and '\\' not in name and '..' not in PurePosixPath(name).parts
        and name.startswith('pipeline/') and name.endswith('.py')
        and isinstance(sha, str) and re.fullmatch('[a-f0-9]{64}', sha)
        for name, sha in value.items())


def _trusted_baseline(root):
    root = Path(root).resolve()
    resources = root / 'resources/source_cache_compat'
    baseline_path = resources / 'q23/baseline.json'
    pair_path = resources / 'current-release.json'
    for path in (resources, baseline_path, pair_path):
        if path.is_symlink():
            raise ValueError('Untrusted compatibility resource')
        path.resolve().relative_to(root)
    if digest(baseline_path) != _BASELINE_SHA256 or digest(pair_path) != RELEASE_MANIFEST_SHA256:
        raise ValueError('Unknown source baseline')
    baseline = json.loads(baseline_path.read_text(encoding='utf-8'))
    pair = json.loads(pair_path.read_text(encoding='utf-8'))
    old = baseline.get('pipeline_sha256')
    current = pair.get('current_pipeline_sha256')
    if (baseline.get('schema_version') != 1 or baseline.get('release') != 'q23'
            or not _valid_map(old) or len(old) != 63
            or pair.get('schema_version') != 1 or pair.get('from_release') != 'q23'
            or pair.get('to_release') != 'q24' or pair.get('baseline_sha256') != _BASELINE_SHA256
            or not _valid_map(current) or pipeline_files(root) != current):
        raise ValueError('Unknown compatibility pair')
    if pair.get('verifier_policy') != 'pinned-release-v1':
        raise ValueError('Unknown compatibility verifier policy')
    verifier = root / 'tools/source_cache_compat.py'
    verifier.resolve().relative_to(root)
    if verifier.is_symlink():
        raise ValueError('Untrusted compatibility verifier')
    normalized, count = re.subn(r"(?m)^RELEASE_MANIFEST_SHA256 = '[a-f0-9]{64}'$",
        "RELEASE_MANIFEST_SHA256 = '" + '0' * 64 + "'", verifier.read_text(encoding='utf-8'))
    if count != 1 or pair.get('verifier_normalized_sha256') != hashlib.sha256(normalized.encode('utf-8')).hexdigest():
        raise ValueError('Compatibility verifier changed')
    source = resources / 'q23/source'
    if pipeline_files(source) != old:
        raise ValueError('Legacy source evidence changed')
    return old


def known_q23_matches(cached, primary, secondary, language, *, root, config_data_dir,
                      data_dir=None, video_context=None):
    """Replay the old exact byte stream, with at most the old roots' 3! orders."""
    try:
        old = _trusted_baseline(root)
        code_paths = sorted(Path(root) / name for name in old)
        prefix = hashlib.sha256()
        for path in (Path(primary), Path(secondary), *code_paths):
            prefix.update(str(path.resolve()).encode('utf-8'))
            name = path.relative_to(root).as_posix() if path in code_paths else None
            value = old[name] if name else digest(path)
            prefix.update(value.encode('ascii') if value is not None else b'missing')
        # Preserve v1 Path equality and aliases; v2's resolved-root sorting must
        # never be substituted into this legacy replay.
        roots = tuple({Path(config_data_dir), Path(data_dir or config_data_dir), Path(root) / 'pipeline/data'})
        root_bytes = {}
        for directory in roots:
            body = bytearray()
            for name in data_names(language):
                path = directory / name
                value = digest(path)
                body.extend(str(path.resolve()).encode('utf-8'))
                body.extend(value.encode('ascii') if value is not None else b'missing')
            root_bytes[directory] = bytes(body)
        context = video_context or {}
        tail = json.dumps({'version': 1, 'source_language': language,
            'clip_start_ms': context.get('clip_start_ms', 0),
            'clip_end_ms': context.get('clip_end_ms'),
            'task_evidence_sha256': context.get('task_evidence_sha256')}, sort_keys=True).encode('utf-8')
        for order in itertools.permutations(roots):
            candidate = prefix.copy()
            for directory in order:
                candidate.update(root_bytes[directory])
            candidate.update(tail)
            if candidate.hexdigest() == cached.get('fingerprint'):
                return True
        return False
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def cache_matches(cached, current_fingerprint, primary, secondary, language, **kwargs):
    if (not isinstance(cached, dict) or type(cached.get('version')) is not int
            or cached['version'] != 1 or cached.get('fingerprint_algorithm') not in {None, ALGORITHM}):
        return False
    if cached.get('fingerprint') == current_fingerprint:
        return True
    if cached.get('fingerprint_algorithm') is not None:
        return False
    return known_q23_matches(cached, primary, secondary, language, **kwargs)


def _dependency_paths(root, config_data_dir, data_dir, language):
    root = Path(root)
    paths = list((root / 'pipeline').rglob('*.py'))
    paths.append(root / 'tools/source_cache_compat.py')
    resource = root / 'resources/source_cache_compat'
    paths.extend(path for path in resource.rglob('*') if path.is_file())
    for directory in {Path(config_data_dir), Path(data_dir or config_data_dir), root / 'pipeline/data'}:
        paths.extend(directory / name for name in data_names(language))
    return paths


@dataclass(frozen=True)
class FrozenSourceProof:
    """An in-memory, task-local snapshot; cannot be restored from a job flag."""
    root: Path
    config_data_dir: str
    data_dir: str | None
    language: str
    extra_paths: tuple[str, ...]
    part_manifest_base: str | None
    signatures: tuple[tuple[str, str | None], ...]

    def _snapshot(self):
        paths = _dependency_paths(self.root, self.config_data_dir, self.data_dir, self.language)
        paths.extend(Path(path) for path in self.extra_paths)
        if self.part_manifest_base:
            base = Path(self.part_manifest_base)
            paths.extend(path for path in base.parent.glob(base.name + '.part-*')
                         if re.fullmatch(re.escape(base.name) + r'\.part-\d+', path.name))
        return tuple(sorted({str(path.resolve()): digest(path) for path in paths}.items()))

    def validate(self):
        if self._snapshot() != self.signatures:
            raise ValueError(_FROZEN)

    def read_cache(self, path):
        """Parse exactly the bytes covered by the recovery proof."""
        raw = Path(path).read_bytes()
        if hashlib.sha256(raw).hexdigest() != dict(self.signatures).get(str(Path(path).resolve())):
            raise ValueError(_FROZEN)
        self.validate()
        return json.loads(raw.decode('utf-8'))

    @classmethod
    def capture(cls, root, config_data_dir, data_dir, language, paths, expected,
                *, part_manifest_base=None):
        proof = cls(Path(root), str(config_data_dir), data_dir, language,
                    tuple(str(Path(path).resolve()) for path in paths),
                    str(Path(part_manifest_base).resolve()) if part_manifest_base else None, ())
        snapshot = proof._snapshot()
        values = dict(snapshot)
        if any(values.get(str(Path(path).resolve())) != value for path, value in expected.items()):
            raise ValueError(_FROZEN)
        return cls(proof.root, proof.config_data_dir, proof.data_dir, proof.language,
                   proof.extra_paths, proof.part_manifest_base, snapshot)
