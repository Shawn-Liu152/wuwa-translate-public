import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from pipeline import pipeline_manifest as manifest
from pipeline.process_output import OutputBuffer
from pipeline.subtitle_burner import hardware_startup_failure
from web import range_media, segment_delivery
from web.downloads import _same_contents
from tools.source_cache_compat import digest


def test_bounded_segment_failure_is_observed_before_first_result():
    started = []
    ready = threading.Event()

    def encode(i, abort):
        started.append(i)
        if i == 0:
            ready.set()
            assert threading.Event().wait(.01) is False
            for _ in range(100):
                if abort():
                    return
                threading.Event().wait(.01)
            pytest.fail("missing abort")
        assert ready.wait(2)
        raise ValueError("stop")

    with pytest.raises(ValueError, match="stop"):
        segment_delivery._encode_ordered(range(6), 2, encode)
    assert sorted(started) == [0, 1]


def test_ordered_outputs_and_abort_aware_reader():
    assert segment_delivery._encode_ordered(range(6), 2, lambda i, abort: 2*i) == list(range(0, 12, 2))
    buffer = OutputBuffer(1)
    assert buffer.offer("first")
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(buffer.offer, "extra")
        buffer.stopped.set()
        assert not waiting.result(2)
    assert buffer.get() == "first"


@pytest.mark.parametrize("size", [0, 1, 65536, 65537, 200000])
def test_exact_compare_and_digest(tmp_path, size):
    import hashlib
    a, b = tmp_path / "a", tmp_path / "b"
    data = b'0' * size
    a.write_bytes(data)
    b.write_bytes(data)
    assert digest(a) == hashlib.sha256(data).hexdigest()
    assert _same_contents(a, b)
    b.write_bytes(data[:-1] + b'1')
    assert not _same_contents(a, b)


def test_range_poll_is_bounded_and_local_stop_immediate(monkeypatch):
    now = [0.]
    monkeypatch.setattr(range_media.time, "monotonic", lambda: now[0])
    calls = []
    control = range_media._Control(lambda: calls.append(1), None, 16)
    control.check()
    for _ in range(64):
        control.check(streaming=True)
    assert len(calls) == 1
    now[0] = .101
    control.check(streaming=True)
    assert len(calls) == 2
    control.stop.set()
    with pytest.raises(manifest.PipelineCancelled):
        control.check(streaming=True)


def test_hardware_fallback_only_at_start():
    for clip in (True, False):
        assert hardware_startup_failure("Driver does not support", .5, range_clip=clip)
        assert not hardware_startup_failure("NVENC", 1., range_clip=clip)
        assert not hardware_startup_failure("invalid audio header", 0., range_clip=clip)


def test_manifest_dispatch_boundary_and_old_record_on_failure(tmp_path, monkeypatch):
    path = tmp_path / 'job.manifest.json'
    job = dict(schema_version=1, batches={})
    writer = manifest.ThrottledManifestWriter(str(path), job)
    writer.set_batch("1", "running", ids=[1])
    writer.flush()
    original = path.read_bytes()
    assert manifest.load_manifest(str(path))["batches"]["1"]["state"] == "running"
    writer.set_batch("1", "success", ids=[1], results=[{"id": 1, "text": "字"}])
    monkeypatch.setattr(manifest.os, "replace", lambda *_: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError):
        writer.flush(force=True)
    assert path.read_bytes() == original
    assert not list(tmp_path.glob("*.tmp"))
