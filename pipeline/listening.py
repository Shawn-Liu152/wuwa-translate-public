"""Task-scoped, bounded listening for single-source English YouTube jobs."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import contextmanager
import hashlib
import threading
import json
from pathlib import Path
import sys
import tempfile

from pipeline.local_transcribe import listening_comparisons, listening_windows, _signals
from pipeline.pipeline_manifest import raise_if_cancelled
from pipeline.risk_queue_store import _atomic_payload


def _binding(video, windows, items):
    stat = Path(video).stat()
    payload = [stat.st_size, stat.st_mtime_ns, windows, [
        (k, v.get("start"), v.get("end"), v.get("source_text"), _signals(v))
        for k,v in sorted(items.items())]]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf8")).hexdigest()


def _worker(video, request):
    worker = Path(__file__).with_name("tools") / "listen_windows.py"
    return [sys.executable, "-I", "-B", "-W", "ignore::UserWarning", "-X", "utf8",
            str(worker), str(video), str(request)]


def _read_result(request, plan, code, cancel_check):
    raise_if_cancelled(cancel_check)
    if code:
        return {"status":"worker_failed", "exit":code}
    obs = json.loads(request.with_name("observations.json").read_text(encoding="utf8"))
    if [[w["start"], w["end"]] for w in obs["windows"]] != plan:
        raise ValueError("listening window mismatch")
    return {**obs, "status":"complete"}


@contextmanager
def prepare_listener(video, evidence_dir, run, enabled):
    """Load weights while translating, with no access to a plan or task budget."""
    if not enabled or not video or (Path(evidence_dir) / "listening-v1.started").exists():
        yield None
        return
    try:
        scratch = tempfile.TemporaryDirectory(prefix="listen-warm-")
    except OSError:
        yield None
        return
    with scratch, ThreadPoolExecutor(max_workers=1) as pool:
        stop = threading.Event()
        request = Path(scratch.name) / "request.json"
        future = pool.submit(run, [*_worker(video, request), "--warm"], stop.is_set)
        try:
            yield request, future
        finally:
            stop.set()


def _observe(video, plan, root, run, cancel_check, warm=None):
    if warm is not None:
        request, future = warm
        if not future.done():
            raise_if_cancelled(cancel_check)
            _atomic_payload(request, plan)
            # Once submitted, never dispatch a second worker, even on failure.
            while not future.done():
                raise_if_cancelled(cancel_check)
                try:
                    future.result(timeout=0.2)
                except FutureTimeout:
                    continue
            return _read_result(request, plan, future.result(), cancel_check)
    with tempfile.TemporaryDirectory(dir=root, prefix=".listening-") as scratch:
        request = Path(scratch)/"request.json"
        _atomic_payload(request, plan)
        return _read_result(request, plan, run(_worker(video, request), cancel_check), cancel_check)


def collect(video, evidence_dir, generated, results, blockers, run, cancel_check,
            *, media_offset_ms=0, media_end_ms=None, warm=None):
    """Never grant a decision. A repeated call reuses only a matching completed job."""
    selected = {item["key"]:item for item in generated
                if item.get("needs_audio_evidence") and
                (_signals(item) or item["key"] in blockers)}
    windows = listening_windows(selected.values(), media_offset_ms=media_offset_ms,
                                media_end_ms=media_end_ms)
    if not selected:
        return
    plan = [[w.start_ms-media_offset_ms,w.end_ms-media_offset_ms] for w in windows]
    root = Path(evidence_dir)
    destination = root / "listening-v1.json"
    claim = root / "listening-v1.started"
    records = {}
    failure = "budget_or_range"
    raise_if_cancelled(cancel_check)
    try:
        if windows:
            root.mkdir(parents=True, exist_ok=True)
            binding = _binding(video, plan, selected)
            try:
                # Reserve the entire task budget before dispatch. A stopped worker
                # may already have consumed it. Never silently submit it twice.
                with claim.open("x", encoding="ascii") as stream:
                    stream.write(binding)
            except FileExistsError:
                failure = "prior_attempt_unverified"
                if destination.is_file():
                    prior = json.loads(destination.read_text(encoding="utf8"))
                    if prior.get("binding") == binding and claim.read_text(encoding="ascii") == binding:
                        cached = prior["items"]
                        if not isinstance(cached, dict) or not all(
                            isinstance(value, dict) and value.get("status") in ("observed", "empty")
                            and isinstance(value.get("whisper_text"), str) for value in cached.values()
                        ):
                            raise ValueError("invalid listening cache")
                        records = cached
                        failure = "budget_or_range" if prior["status"] == "complete" else "worker_failed"
            else:
                observed = _observe(video, plan, root, run, cancel_check, warm)
                if _binding(video, plan, selected) != binding:
                    raise ValueError("input changed during listening")
                if observed["status"] == "complete":
                    for window, obs in zip(windows, observed["windows"]):
                        records.update(listening_comparisons(window, selected, obs["words"]))
                else:
                    failure = "worker_failed"
                raise_if_cancelled(cancel_check)
                _atomic_payload(destination, {
                    "version":1, "binding":binding, "items":records, "media_offset_ms":media_offset_ms,
                    "planned_ms":sum(b-a for a,b in plan), "candidate_count":len(selected),
                    "unobserved_keys":sorted(set(selected)-records.keys()), **observed,
                })
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        records = {}
        failure = "evidence_unavailable"
    raise_if_cancelled(cancel_check)
    for key in selected:
        item = results.setdefault(key, {"key":key})
        record = records.get(key) or {"status":failure}
        item["listening_evidence"] = record
        item["local_evidence_text"] = record.get("whisper_text", "")
        item["local_error"] = "" if record.get("status") == "observed" else "local whisper " + record["status"]
        item["local_evidence"] = ""
        # A cached automatic decision must not certify uncertain source audio.
        item["state"] = "review"
