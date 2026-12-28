"""Bind a reconstruction to the exact preparation that produced its input."""
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from pipeline.pipeline_manifest import file_sha256


def _seal(cache):
    payload = {k: v for k, v in cache.items() if k != 'reconstruction_sha256'}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def validate_binding(cache, paths, language):
    original = paths['union'] + '.before-reconstruction.srt'
    outputs = cache['outputs']
    if not ('reconstruction' in cache or 'reconstruction_sha256' in cache
            or original in outputs or paths['reconstruction_trace'] in outputs):
        return  # Legacy preparation. Its output and manifest checks still apply.
    binding = cache['reconstruction']
    if (binding['version'] != 1 or binding['language'] != language
            or language not in ('ja', 'ko') or cache['reconstruction_sha256'] != _seal(cache)
            or original not in outputs or paths['reconstruction_trace'] not in outputs):
        raise ValueError('Invalid reconstruction binding')


def _replace_bytes(path, data):
    with NamedTemporaryFile(dir=Path(path).parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def begin(paths, language, atomic_json):
    union = paths['union']
    cache = json.loads(Path(union + '.prepare-cache.json').read_bytes())
    data = Path(union).read_bytes()
    if hashlib.sha256(data).hexdigest() != cache['outputs'][union]:
        raise ValueError('Source changed before reconstruction')
    # Even a crash during the very first model request must leave evidence.
    atomic_json(paths['reconstruction_trace'], {'status': 'running', 'source_language': language})
    _replace_bytes(union + '.before-reconstruction.srt', data)
    return cache


def publish(paths, language, cache, units, rebuilt, apply, atomic_json):
    from pipeline.preprocess.source_reconstruction import update_trace_applied

    union = paths['union']
    original = union + '.before-reconstruction.srt'
    trace = paths['reconstruction_trace']
    cache_path = union + '.prepare-cache.json'
    outputs = cache['outputs']
    if (json.loads(Path(cache_path).read_bytes()) != cache
            or file_sha256(original) != outputs[union]
            or any(file_sha256(path) != value for path, value in outputs.items())):
        raise ValueError('Preparation changed during reconstruction')
    # Build off to the side. Only the final cache replacement commits this set.
    with NamedTemporaryFile(dir=Path(union).parent, suffix='.srt', delete=False) as stream:
        staged = Path(stream.name)
    try:
        staged.write_bytes(Path(original).read_bytes())
        if file_sha256(str(staged)) != outputs[union]:
            raise ValueError('Reconstruction snapshot changed')
        count, applied = apply(str(staged), units, rebuilt) if rebuilt else (0, set())
        update_trace_applied(trace, applied)
        raw = Path(trace).read_bytes()
        document = json.loads(raw.decode('utf-8-sig'))
        entries = [row for row in document['entries'] if row.get('applied')]
        if (document['summary']['source_language'] != language
                or len(entries) != len(applied)
                or {row['unit_id'] for row in entries} != applied
                or any(row['acceptance'] != 'accepted'
                       or row['canonical_after'] != rebuilt[row['unit_id']]['text']
                       for row in entries)):
            raise ValueError('Reconstruction trace mismatch')
        outputs[original] = outputs[union]
        outputs[trace] = hashlib.sha256(raw).hexdigest()
        outputs[union] = file_sha256(str(staged))
        cache['reconstruction'] = dict(version=1, language=language, applied=sorted(applied))
        cache['reconstruction_sha256'] = _seal(cache)
        os.replace(staged, union)
        if any(file_sha256(path) != value for path, value in outputs.items()):
            raise ValueError('Reconstruction output changed')
        atomic_json(cache_path, cache)
        return count
    finally:
        staged.unlink(missing_ok=True)
