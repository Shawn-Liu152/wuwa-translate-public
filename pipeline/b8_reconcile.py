"""B8 single-writer guard and explicit, one-target operator reconciliation."""
import hashlib
import inspect
import json
import os
import re
import stat
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from pipeline.pipeline_manifest import B8_FORMAT, JournalManifestWriter, utc_now


def _private(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("private regular file required")


@contextmanager
def owner(path):
    """Stable sidecar, independent of checkpoint rotation. OS releases on death."""
    path = Path(path)
    lock = path.with_name(path.name + ".b8.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(lock):
        _private(lock)
    with lock.open("a+b") as stream:
        _private(lock)
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("B8 writer busy or lock unavailable") from exc
        if os.path.lexists(path):
            _private(path)
        yield


def single_writer(fn):
    signature = inspect.signature(fn)

    @wraps(fn)
    def guarded(*args, **kwargs):
        params = signature.bind(*args, **kwargs).arguments
        path = params.get("manifest_path")
        if path is None:
            output = params.get("output_path")
            if output is None:
                from pipeline.config import Config
                stem = Path(params["input_path"]).stem
                output = Path(Config.OUTPUT_DIR) / (stem + ".zh.srt")
            path = str(output) + ".manifest.json"
        path = Path(path)
        use_b8 = params.get("manifest_storage") == B8_FORMAT
        if not use_b8 and params.get("resume") and path.is_file():
            doc = json.loads(path.read_bytes())
            use_b8 = isinstance(doc, dict) and doc.get("storage_format") == B8_FORMAT
        if not use_b8:
            return fn(*args, **kwargs)
        with owner(path):
            return fn(*args, **kwargs)
    return guarded


def _snapshot(path):
    _private(path)
    raw = path.read_bytes()
    observed = {}
    state, seq, _, wal, offset = JournalManifestWriter._replay(
        path, doc=json.loads(raw), observed=observed)
    if offset != wal.stat().st_size:
        raise ValueError("torn WAL requires separate recovery")
    if (state.get("schema_version") != 1 or not isinstance(state.get("options"), dict)
            or not re.fullmatch("[0-9a-f]{64}", state.get("input", {}).get("sha256", ""))
            or type(state.get("preflight_pending", False)) is not bool):
        raise ValueError("invalid receipt metadata")
    targets = ["preflight"] if state.get("preflight_pending") else []
    for key, item in state["batches"].items():
        if (not re.fullmatch("0|[1-9][0-9]*", key) or not isinstance(item, dict)
                or type(item.get("dispatch_pending", False)) is not bool
                or item.get("state") not in {"pending", "running", "failed", "success"}
                or not isinstance(item.get("ids"), list) or not item["ids"]
                or (item["state"] == "success" and item.get("dispatch_pending"))):
            raise ValueError("invalid receipt batch")
        if item["state"] == "running" or item.get("dispatch_pending"):
            targets.append(key)
    token = hashlib.sha256(hashlib.sha256(raw).digest() +
                           bytes.fromhex(observed[str(wal)])).hexdigest()
    return state, {"fingerprint": token, "sequence": seq, "pending": targets}


def status(path):
    return _snapshot(Path(path))[1]


def confirm_not_charged(path, target, expected, receipt_sha256):
    """Requires external operator verification. Never calls a provider or resumes."""
    path = Path(path)
    if not re.fullmatch("[0-9a-f]{64}", receipt_sha256):
        raise ValueError("expected a receipt SHA-256")
    with owner(path):
        state, view = _snapshot(path)
        if view["fingerprint"] != expected or target not in view["pending"]:
            raise ValueError("stale fingerprint or target is not pending")
        writer = JournalManifestWriter.resume(str(path), expected=state)
        if status(path) != view:
            raise ValueError("manifest changed")
        doc = writer.manifest
        history = doc.setdefault("unbilled_confirmations", [])
        if not isinstance(history, list) or any(
                row["receipt_sha256"] == receipt_sha256 for row in history):
            raise ValueError("invalid history or receipt already used")
        history.append({"target": target, "snapshot": expected,
                        "receipt_sha256": receipt_sha256, "at": utc_now()})
        if target == "preflight":
            del doc["preflight_pending"]
        else:
            doc["batches"][target].update(state="pending", dispatch_pending=False)
        writer.flush(force=True)
        return status(path)
