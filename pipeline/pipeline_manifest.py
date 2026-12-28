"""Persistent, atomic state for resumable long-video subtitle workflows."""
from __future__ import annotations

import hashlib
import io
import json
import stat
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Any, Dict, Iterable

from pipeline.languages import normalize_language_pair
from pipeline.safe_errors import public_error_fields
from pipeline.translation_diagnostics import sanitize_translation_diagnostic

SCHEMA_VERSION = 1
B8_FORMAT = "b8-journal-v1"
MANIFEST_STORAGE_CHOICES = ("legacy", B8_FORMAT)
BATCH_STATES = {"pending", "running", "success", "failed"}


class PipelineCancelled(RuntimeError):
    """Stop pipeline work without treating cancellation as a batch failure."""


def raise_if_cancelled(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise PipelineCancelled("Task cancelled")


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_manifest(input_path: str, options: Dict[str, Any], entries: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    options = {**options, **normalize_language_pair(options)}
    return {
        "schema_version": SCHEMA_VERSION,
        "input": {"path": Path(input_path).name, "sha256": file_sha256(input_path)},
        "options": options,
        "entries": list(entries),
        "batches": {},
        "artifacts": {},
        "status": "running",
        "updated_at": utc_now(),
    }


def _has_journal_segment(target: Path) -> bool:
    # Brackets in a video title are literal, not glob metacharacters. Enumerate
    # names only (do not follow links); permission failures must fail closed.
    pattern = re.compile(re.escape(target.name) + r"\.[0-9a-f]{32}\.wal", re.IGNORECASE)
    try:
        with os.scandir(target.parent) as files:
            return any(pattern.fullmatch(item.name) for item in files)
    except FileNotFoundError:
        return False


def _reject_orphaned_journal(target, doc):
    if (not isinstance(doc, dict) or "checkpoint" in doc or "storage_format" in doc
            or _has_journal_segment(target)):
        raise ValueError("B8 checkpoint missing or inconsistent; reconcile before recovery")


def manifest_storage_for_job(path, requested=None, *, resume=False, fresh=False):
    """Select once per Round 1 job; neither writer converts another format."""
    if requested is not None and requested not in MANIFEST_STORAGE_CHOICES:
        raise ValueError("unknown manifest storage")
    target = Path(path)
    if not target.exists():
        # An orphaned WAL cannot establish that the provider was never called.
        if target.is_symlink() or _has_journal_segment(target):
            raise ValueError("B8 checkpoint missing; reconcile before starting a new task")
        return requested or "legacy"
    doc = json.loads(target.read_bytes())
    if not isinstance(doc, dict):
        raise ValueError("invalid manifest")
    current = doc.get("storage_format", "legacy")
    if current == "legacy":
        _reject_orphaned_journal(target, doc)
    if current not in MANIFEST_STORAGE_CHOICES or requested not in (None, current):
        raise ValueError("manifest storage mismatch; use the original mode or a new path")
    if current == B8_FORMAT and (not resume or fresh):
        raise ValueError("B8 checkpoint already exists; resume or choose a new path")
    return current


def read_manifest_snapshot(path, *, observed=None, allow_journal=True):
    """Read one snapshot, binding exactly the checkpoint and WAL bytes replayed."""
    target = Path(path)
    raw = target.read_bytes()
    doc = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(doc, dict):
        raise ValueError("invalid manifest")
    if observed is not None:
        observed[str(target)] = hashlib.sha256(raw).hexdigest()
    if "storage_format" in doc:
        if not allow_journal:
            raise ValueError("B8 is only supported in Round 1")
        return JournalManifestWriter._replay(target, doc=doc, observed=observed)[0]
    _reject_orphaned_journal(target, doc)
    return doc


def load_manifest(path: str) -> Dict[str, Any]:
    manifest = read_manifest_snapshot(path)
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("manifest schema version 不兼容")
    manifest["options"] = {
        **(manifest.get("options") or {}),
        **normalize_language_pair(manifest.get("options") or {}),
    }
    _sanitize_manifest_public_fields(manifest)
    return manifest


def validate_resume(manifest: Dict[str, Any], input_path: str, options: Dict[str, Any]) -> None:
    if manifest["input"]["sha256"] != file_sha256(input_path):
        raise ValueError("输入文件已变化，不能 resume")
    options = {**options, **normalize_language_pair(options)}
    prior = {
        **(manifest.get("options") or {}),
        **normalize_language_pair(manifest.get("options") or {}),
    }
    if prior != options:
        mismatched = [key for key, value in options.items() if prior.get(key) != value]
        # Resume is intentionally allowed after a prior failed batch: the operator may
        # change backend/model while preserving source text and completed results.
        # llm_disable_thinking 是 O-2 的上游 thinking 关闭生效值（探测结果随站点
        # 变化），属后端能力标志而非翻译语义参数，差异不阻断 resume。
        allowed = {"model", "llm_disable_thinking"}
        if any(key not in allowed for key in mismatched):
            raise ValueError("翻译参数已变化，不能 resume")


def save_manifest(path: str, manifest: Dict[str, Any]) -> None:
    # The plain writer must never flatten an active journal or stale sidecar.
    _reject_orphaned_journal(Path(path), manifest)
    _sanitize_manifest_public_fields(manifest)
    manifest["updated_at"] = utc_now()
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            # Submit one UTF-8 text write, retaining the exact on-disk representation.
            output.write(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_path, target)
    except Exception:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise


def set_batch(manifest: Dict[str, Any], batch_id: str, state: str, **data: Any) -> None:
    if state not in BATCH_STATES:
        raise ValueError(f"未知批次状态: {state}")
    previous = dict(manifest["batches"].get(batch_id, {}))
    if state in {"running", "success"} and "error" not in data:
        for key in ("error", "error_code", "upstream_status", "diagnostic"):
            previous.pop(key, None)
    if "diagnostic" in data:
        diagnostic = sanitize_translation_diagnostic(data.pop("diagnostic"))
        if diagnostic is not None and state == "failed":
            data["diagnostic"] = diagnostic
    if "error" in data:
        fields = public_error_fields(
            data.get("error_code"),
            data.get("upstream_status"),
            fallback_code="batch_processing_error",
        )
        data = {
            **data,
            "error": fields["message"],
            "error_code": fields["error_code"],
            "upstream_status": fields["upstream_status"],
        }
    attempts = previous.get("attempts", 0) + (
        1
        if state == "running" and previous.get("state") != "running"
        else 0
    )
    manifest["batches"][batch_id] = {
        **previous, **data, "state": state, "attempts": attempts, "updated_at": utc_now()
    }


def _sanitize_manifest_public_fields(manifest: Dict[str, Any]) -> None:
    """Remove private paths and normalize every persisted batch error in place."""
    input_info = manifest.get("input")
    if isinstance(input_info, dict) and input_info.get("path"):
        input_info["path"] = Path(str(input_info["path"])).name

    artifacts = manifest.get("artifacts") or {}
    if isinstance(artifacts, dict):
        for artifact in artifacts.values():
            if isinstance(artifact, dict) and artifact.get("path"):
                artifact["path"] = Path(str(artifact["path"])).name

    batches = manifest.get("batches") or {}
    if not isinstance(batches, dict):
        return
    for batch in batches.values():
        if not isinstance(batch, dict):
            continue
        if "diagnostic" in batch:
            diagnostic = sanitize_translation_diagnostic(batch.get("diagnostic"))
            if diagnostic is None or batch.get("state") != "failed":
                batch.pop("diagnostic", None)
            else:
                batch["diagnostic"] = diagnostic
        if "error" not in batch:
            continue
        fields = public_error_fields(
            batch.get("error_code"),
            batch.get("upstream_status"),
            fallback_code="batch_processing_error",
        )
        batch["error"] = fields["message"]
        batch["error_code"] = fields["error_code"]
        batch["upstream_status"] = fields["upstream_status"]


class ThrottledManifestWriter:
    """Coalesce full-manifest rewrites for long jobs (fixes O(n^2) write cost).

    每个成功批次都整份 JSON 重写 manifest 会随批次数线性变慢，并且
    全程在调用方锁内执行、串行化并发批次（2026-09-03 实测：2000 条
    63 批合计 1229ms，单次写从 2.5ms 涨到 19.2ms）。

    策略：
    - failed / cancelled（pending）状态立即落盘——失败原因必须持久化；
    - running / success 状态累计 ``flush_every`` 批或距上次写超过
      ``flush_interval`` 秒才落盘；
    - 调用方在终态（completed/failed/validation 失败）和批处理循环
      结束后必须调用 :meth:`flush` 强制落盘。

    崩溃窗口：进程被硬杀时，最近未落盘的批次在 resume 时会重译
    （最多 ``flush_every - 1`` 批），语义与逐批落盘兼容。
    """

    def __init__(
        self,
        path: str,
        manifest: Dict[str, Any],
        *,
        lock: threading.RLock | None = None,
        flush_every: int = 8,
        flush_interval: float = 30.0,
    ) -> None:
        self._path = path
        self._manifest = manifest
        self._lock = lock or threading.RLock()
        self._flush_every = max(1, int(flush_every))
        self._flush_interval = max(0.0, float(flush_interval))
        self._dirty = 0
        self._last_flush = time.monotonic()

    @property
    def pending_batches(self) -> int:
        """尚未落盘的 set_batch 次数（供测试与诊断）。"""
        with self._lock:
            return self._dirty

    def set_batch(self, batch_id: str, state: str, **data: Any) -> None:
        with self._lock:
            set_batch(self._manifest, batch_id, state, **data)
            self._dirty += 1
            if (
                state in {"failed", "pending"}
                or self._dirty >= self._flush_every
                or time.monotonic() - self._last_flush >= self._flush_interval
            ):
                self.flush()

    def flush(self, *, force: bool = False) -> None:
        """把累积的批次状态写入磁盘。

        无脏数据且 force=False 时不产生写放大；force=True 用于
        调用方修改了 manifest 顶层字段（status/metrics）后的强制落盘。
        """
        with self._lock:
            try:
                if self._dirty or force:
                    save_manifest(self._path, self._manifest)
                    self._dirty = 0
            finally:
                self._last_flush = time.monotonic()


def successful_batch_results(manifest: Dict[str, Any], batch_id: str) -> list[Dict[str, Any]] | None:
    batch = manifest.get("batches", {}).get(batch_id)
    if not batch or batch.get("state") != "success":
        return None
    results = batch.get("results") or []
    expected_ids = {int(item) for item in batch.get("ids", [])}
    result_ids = {
        int(item.get("id")) for item in results
        if item.get("id") is not None
        and str(item.get("translated", "")).strip()
    }
    if results and (not expected_ids or result_ids == expected_ids):
        return results
    return None


def partial_batch_results(manifest: Dict[str, Any], batch_id: str) -> list[Dict[str, Any]]:
    """Return non-empty reusable results even when a batch is incomplete."""
    batch = manifest.get("batches", {}).get(batch_id) or {}
    expected_ids = {int(item) for item in batch.get("ids", [])}
    reusable: dict[int, Dict[str, Any]] = {}
    for item in batch.get("results") or []:
        try:
            item_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if ((not expected_ids or item_id in expected_ids)
                and str(item.get("translated", "")).strip()):
            reusable[item_id] = item
    return list(reusable.values())


def summarize_manifest_metrics(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Aggregate stable batch metrics for the Web dashboard."""
    batches = list((manifest.get("batches") or {}).values())
    successful = [batch for batch in batches if batch.get("state") == "success"]
    metrics = [batch.get("metrics") or {} for batch in batches]
    glossary_counts = [
        int(item.get("glossary_terms", 0))
        for item in metrics
    ]
    summary = {
        "batch_count": len(batches),
        "successful_batches": len(successful),
        "attempts": sum(int(batch.get("attempts", 0)) for batch in batches),
        "response_attempts": sum(
            int(item.get("response_attempts", 0)) for item in metrics
        ),
        "tokens_in": sum(int(item.get("tokens_in", 0)) for item in metrics),
        "tokens_out": sum(int(item.get("tokens_out", 0)) for item in metrics),
        "cost": round(
            sum(float(item.get("cost", 0.0)) for item in metrics),
            8,
        ),
        "elapsed_seconds": round(
            sum(float(item.get("elapsed_seconds", 0.0)) for item in metrics),
            3,
        ),
        "average_glossary_terms": round(
            sum(glossary_counts) / max(len(glossary_counts), 1),
            2,
        ),
        "max_glossary_terms": max(glossary_counts, default=0),
    }
    if any("translatable_units" in item for item in metrics):
        summary.update({
            "translatable_units": sum(
                int(item.get("translatable_units", 0)) for item in metrics
            ),
            "glossary_hit_units": sum(
                int(item.get("glossary_hit_units", 0)) for item in metrics
            ),
            "glossary_match_occurrences": sum(
                int(item.get("glossary_match_occurrences", 0)) for item in metrics
            ),
        })
    return summary


# The opt-in B8 envelope is deliberately NOT a schema-1 file. Legacy readers
# must reject it rather than silently dispatch from a stale checkpoint.


def _journal_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _journal_record(payload: dict) -> bytes:
    value = _journal_bytes(payload)
    return hashlib.sha256(value).hexdigest().encode("ascii") + b" " + value + b"\n"


def _read_record(line: bytes) -> dict:
    digest, _, value = line.rstrip(b"\n").partition(b" ")
    if not line.endswith(b"\n") or hashlib.sha256(value).hexdigest().encode("ascii") != digest:
        raise ValueError("invalid B8 record")
    return json.loads(value)


def _journal_atomic(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Same bounded retry policy as web.job_storage.retry_json_replace.
        # Never retry writes, fsync failures, or non-sharing errors here.
        for attempt in range(6):
            try:
                os.replace(name, path)
                break
            except OSError as error:
                sharing = getattr(error, "winerror", None) in {5, 32, 33}
                if attempt == 5 or not (sharing or isinstance(error, PermissionError)):
                    raise
                time.sleep(0.15 * (attempt + 1))
    finally:
        if os.path.exists(name):
            os.unlink(name)


class JournalManifestWriter:
    """Opt-in Round 1 journal with a single owning process.

    One owner per path, with worker threads sharing the same lock. The checkpoint
    points to an already-durable, generation-specific WAL. Retire old segments
    only *after* swapping the checkpoint. On a crash before the swap, replay the
    old segment; after it, use the new one. No cross-process writer arbitration,
    reader coordination or power-loss guarantee is implied by these tests.
    """

    def __init__(self, path: str, manifest: dict, *, lock=None, checkpoint_every: int = 64):
        self.path = Path(path)
        self.manifest = manifest
        self._lock = lock or threading.RLock()
        self._every = max(1, int(checkpoint_every))
        self.bytes_written = 0
        self.syncs = 0
        self._seq = 0
        self._wal = None
        self._poisoned = False

    @classmethod
    def create(cls, path: str, manifest: dict, **kwargs):
        self = cls(path, manifest, **kwargs)
        if self.path.exists() or self.path.is_symlink() or _has_journal_segment(self.path):
            raise FileExistsError("B8 requires a new path")
        if manifest.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise ValueError("invalid inner manifest version")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _sanitize_manifest_public_fields(manifest)
        self._rotate()
        self._remember()
        return self

    @staticmethod
    def _segment(path, generation):
        if (not isinstance(generation, str) or len(generation) != 32
                or set(generation) - set("0123456789abcdef")):
            raise ValueError("invalid B8 generation")
        return path.with_name(path.name + "." + generation + ".wal")

    @classmethod
    def _replay(cls, path: Path, *, doc=None, observed=None):
        if doc is None:
            doc = json.loads(path.read_bytes())
        if not isinstance(doc, dict) or doc.get("storage_format") != B8_FORMAT:
            raise ValueError("unknown B8 storage version")
        blob = doc.get("checkpoint")
        if (not isinstance(blob, dict) or "schema_version" in doc
                or doc.get("sha256") != hashlib.sha256(_journal_bytes(blob)).hexdigest()):
            raise ValueError("invalid B8 checkpoint")
        state = blob.get("manifest")
        if (not isinstance(state, dict) or not isinstance(state.get("entries"), list)
                or not isinstance(state.get("batches"), dict)
                or state.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION):
            raise ValueError("invalid inner manifest version")
        generation = blob.get("generation")
        wal = cls._segment(path, generation)
        info = wal.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("B8 requires a private regular segment")
        seq = blob.get("sequence")
        if type(seq) is not int or seq < 0:
            raise ValueError("invalid B8 checkpoint sequence")
        raw = wal.read_bytes()
        if observed is not None:
            observed[str(wal)] = hashlib.sha256(raw).hexdigest()
        with io.BytesIO(raw) as src:
            header = _read_record(src.readline())
            if header != {"format": B8_FORMAT, "generation": generation, "sequence": seq}:
                raise ValueError("B8 segment/checkpoint mismatch")
            offset = src.tell()
            for line in src:
                if not line.endswith(b"\n"):
                    # Only unfinished EOF fragments may be discarded. A newline-
                    # terminated checksum failure is never treated as a torn write.
                    break
                event = _read_record(line)
                if (not isinstance(event, dict) or event.get("generation") != generation
                        or event.get("sequence") != seq + 1
                        or not isinstance(event.get("meta"), dict)
                        or event["meta"].get("schema_version") != state.get("schema_version")
                        or not isinstance(event.get("batches"), dict)
                        or not isinstance(event.get("deleted"), list)):
                    raise ValueError("invalid B8 event sequence or version")
                seq += 1
                batches = state["batches"]
                for key in event["deleted"]:
                    del batches[key]
                batches.update(event["batches"])
                state = {**event["meta"], "entries": state["entries"], "batches": batches}
                offset += len(line)
        _sanitize_manifest_public_fields(state)
        return state, seq, generation, wal, offset

    @classmethod
    def load(cls, path: str) -> dict:
        return cls._replay(Path(path))[0]

    @classmethod
    def resume(cls, path: str, *, expected=None, **kwargs):
        state, seq, generation, wal, offset = cls._replay(Path(path))
        if expected is not None and state != expected:
            raise ValueError("B8 state changed before resume")
        self = cls(path, state, **kwargs)
        self._seq, self._generation, self._wal = seq, generation, wal
        if offset != wal.stat().st_size:
            with wal.open("r+b") as stream:
                stream.truncate(offset)
                stream.flush()
                os.fsync(stream.fileno())
                self.syncs += 1
        self._remember()
        return self

    def _remember(self):
        from copy import deepcopy
        self._entries = deepcopy(self.manifest["entries"])
        self._snapshot = deepcopy(self.manifest["batches"])
        self._meta = deepcopy(self._metadata())

    def _metadata(self):
        return {k: v for k, v in self.manifest.items() if k not in ("entries", "batches")}

    def _rotate(self):
        import uuid
        generation = uuid.uuid4().hex
        wal = self._segment(self.path, generation)
        header = _journal_record({"format": B8_FORMAT, "generation": generation,
                                  "sequence": self._seq})
        blob = {"generation": generation, "sequence": self._seq, "manifest": self.manifest}
        data = _journal_bytes({"storage_format": B8_FORMAT, "checkpoint": blob,
                               "sha256": hashlib.sha256(_journal_bytes(blob)).hexdigest()})
        _journal_atomic(wal, header)
        _journal_atomic(self.path, data)
        self.bytes_written += len(data) + len(header)
        self.syncs += 2
        prior = self._wal
        self._generation, self._wal = generation, wal
        if prior is not None:
            try:
                prior.unlink()
            except OSError:
                pass  # Closed generation left for offline cleanup, never replayed.

    def set_batch(self, batch_id: str, state: str, **data: Any) -> None:
        # Running, success, pending and failed all durable on return. A failed
        # flush poisons this owner; reopening is the only safe retry.
        with self._lock:
            if self._poisoned:
                raise RuntimeError("reload B8 writer after failed persistence")
            set_batch(self.manifest, batch_id, state, **data)
            self.flush(force=True)

    def flush(self, *, force: bool = False) -> None:
        from copy import deepcopy
        with self._lock:
            if self._poisoned:
                raise RuntimeError("reload B8 writer after failed persistence")
            if not force:
                return  # set_batch is itself synchronous
            self._poisoned = True
            data = self.manifest
            if (data["entries"] != self._entries
                    or data.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION):
                raise ValueError("B8 input/version changed; explicit rebase required")
            _sanitize_manifest_public_fields(data)
            batches = data["batches"]
            diff = {k: v for k, v in batches.items() if self._snapshot.get(k) != v}
            deleted = sorted(self._snapshot.keys() - batches.keys())
            meta = self._metadata()
            if diff or deleted or meta != self._meta:
                meta["updated_at"] = data["updated_at"] = utc_now()
                line = _journal_record({"generation": self._generation,
                                        "sequence": self._seq + 1, "meta": meta,
                                        "deleted": deleted, "batches": diff})
                with self._wal.open("r+b") as stream:
                    stream.seek(0, os.SEEK_END)
                    if stream.write(line) != len(line):
                        raise OSError("incomplete B8 append")
                    stream.flush()
                    os.fsync(stream.fileno())
                self._seq += 1
                self.bytes_written += len(line)
                self.syncs += 1
                self._snapshot.update(deepcopy(diff))
                for key in deleted:
                    del self._snapshot[key]
                self._meta = deepcopy(meta)
                if self._seq % self._every == 0:
                    self._rotate()
            self._poisoned = False

    def checkpoint(self):
        with self._lock:
            self.flush(force=True)
            self._poisoned = True
            self._rotate()
            self._poisoned = False
