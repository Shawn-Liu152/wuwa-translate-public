"""Small persistence helpers shared by the Web job orchestrator."""

from __future__ import annotations

import io
import json
from contextlib import contextmanager
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_activity_timestamp(value: Any) -> datetime | None:
    """Parse a local activity timestamp; return None when unusable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.astimezone()
    return stamp


@contextmanager
def temporary_json(path: Path):
    """Reserve a private sibling; remove uncommitted files on every exit."""
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as output:
            yield output, temporary
    finally:
        temporary.unlink(missing_ok=True)


def retry_json_replace(commit):
    """Re-run the caller's commit checks after each Windows sharing violation."""
    for attempt in range(6):
        try:
            return commit()
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.15 * (attempt + 1))


def atomic_json(path: Path, payload: dict) -> None:
    """Write JSON atomically with a bounded Windows handle-contention retry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with temporary_json(path) as (output, temporary):
        with io.TextIOWrapper(output, encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        retry_json_replace(lambda: os.replace(temporary, path))
