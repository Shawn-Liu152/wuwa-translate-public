"""Task-scoped, bounded listening for single-source English YouTube jobs."""
from __future__ import annotations

import hashlib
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


def _observe(video, plan, root, run, cancel_check):
    with tempfile.TemporaryDirectory(dir=root, prefix=".listening-") as scratch:
        request = Path(scratch)/"request.json"
        _atomic_payload(request, plan)
        worker = Path(__file__).with_name("tools") / "listen_windows.py"
        code = run([sys.executable, "-I", "-B", "-W", "ignore::UserWarning", "-X", "utf8", str(worker),
                    str(video), str(request)], cancel_check)
        raise_if_cancelled(cancel_check)
        if code:
            return {"status":"worker_failed", "exit":code}
        obs = json.loads(request.with_name("observations.json").read_text(encoding="utf8"))
        timings = [[w["start"], w["end"]] for w in obs["windows"]]
        if timings != plan:
            raise ValueError("listening window mismatch")
        return {**obs, "status":"complete"}


def collect(video, evidence_dir, generated, results, blockers, run, cancel_check,
            *, media_offset_ms=0, media_end_ms=None):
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
                observed = _observe(video, plan, root, run, cancel_check)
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
