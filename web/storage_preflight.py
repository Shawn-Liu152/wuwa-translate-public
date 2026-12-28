"""Forecast media peaks separately from the sampled aggregate task-root quota.

Forecasts are advisory estimates, not encoder guarantees. Runtime guards remain
necessary: bitrate, remux overhead and unrelated disk writers can change usage.
Only selected formats are counted; raw metadata/URLs are never returned.
"""
from __future__ import annotations

import math
import shutil
from dataclasses import dataclass
from pathlib import Path

DEFAULT_RESERVE_BYTES = 128 * 1024**2
_MESSAGES = {
    "disk_budget_insufficient": "预计任务文件峰值超过任务目录总配额，请清理旧任务或提高配额后重试",
    "disk_space_insufficient": "预计所在磁盘可用空间不足，请清理该磁盘或选择空间充足的任务目录后重试",
    "disk_space_unknown": "无法读取任务目录所在磁盘的可用空间，请检查目录权限后重试",
}


class StoragePreflightError(RuntimeError):
    def __init__(self, error_code: str):
        if error_code not in _MESSAGES:
            error_code = "disk_space_unknown"
        self.error_code = error_code
        super().__init__(_MESSAGES[error_code])


@dataclass(frozen=True)
class StorageEstimate:
    stage: str
    media_bytes: int | None
    additional_bytes: int | None
    estimate_type: str

    def as_dict(self) -> dict:
        return {"stage": self.stage, "media_bytes": self.media_bytes,
                "additional_bytes": self.additional_bytes,
                "estimate_type": self.estimate_type}


def _positive(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    # Bound hostile/exotic metadata so multiplication remains JSON-safe.
    return number if math.isfinite(number) and 0 < number < 10**16 else None


def _format_bytes(info: dict, duration: float | None) -> tuple[int | None, bool]:
    exact = _positive(info.get("filesize"))
    if exact is not None:
        return math.ceil(exact), False
    approximate = _positive(info.get("filesize_approx"))
    if approximate is not None:
        return math.ceil(approximate), True
    bitrate = _positive(info.get("tbr"))
    seconds = _positive(info.get("duration")) or duration
    if bitrate is not None and seconds is not None:
        return math.ceil(bitrate * 1000 * seconds / 8), True
    return None, False


def estimate_download_storage(metadata: dict | None) -> StorageEstimate:
    """Reserve selected input streams plus a simultaneous merged/remuxed copy.

    Unknown selected stream sizes invalidate the whole forecast. A catalog of
    available formats alone cannot identify what the downloader will select.
    """
    if not isinstance(metadata, dict):
        return StorageEstimate("download", None, None, "unknown")
    duration = _positive(metadata.get("duration"))
    selected = metadata.get("requested_formats")
    if not isinstance(selected, list) or not selected:
        selected = metadata.get("requested_downloads")
    if not isinstance(selected, list) or not selected:
        selected = [metadata]
    media_bytes, approximate = 0, False
    for item in selected:
        if not isinstance(item, dict):
            return StorageEstimate("download", None, None, "unknown")
        nested = item.get("requested_formats")
        if isinstance(nested, list) and nested:
            sizes = [_format_bytes(part, duration) if isinstance(part, dict)
                     else (None, False) for part in nested]
            if any(size is None for size, _ in sizes):
                return StorageEstimate("download", None, None, "unknown")
            size = sum(value for value, _ in sizes)
            estimated = any(flag for _, flag in sizes)
        else:
            size, estimated = _format_bytes(item, duration)
        if size is None:
            return StorageEstimate("download", None, None, "unknown")
        media_bytes += size
        approximate = approximate or estimated
    return StorageEstimate("download", media_bytes, media_bytes * 2,
                           "bitrate_estimate" if approximate else "metadata")


def estimate_burn_storage(source_bytes: int, *, duration_seconds=None,
                          width=None, height=None, source_staged=False) -> StorageEstimate:
    """Estimate output plus worst-case input staging (hardlink may fail).

    CRF encoding has no fixed output size. A 2x source estimate is supplemented
    by an 8 Mbps 1080p baseline scaled by frame area, with a 2 Mbps floor.
    This is explicitly a conservative estimate, never an exact upper bound.
    """
    source = max(0, int(source_bytes))
    output = source * 2
    duration = _positive(duration_seconds)
    frame_width, frame_height = _positive(width), _positive(height)
    if duration and frame_width and frame_height:
        bitrate = max(2_000_000, 8_000_000 * frame_width * frame_height / (1920 * 1080))
        output = max(output, math.ceil(duration * bitrate / 8))
    return StorageEstimate("burn", output, output if source_staged else source + output,
                           "burn_estimate")


def check_storage(estimate: StorageEstimate, output_dir: Path | str, *,
                  task_usage_bytes=0, task_limit_bytes=None,
                  reserve_bytes=DEFAULT_RESERVE_BYTES, free_bytes=None) -> dict:
    """Reject a known insufficient peak; return only safe numeric diagnostics.

    task_limit_bytes applies to the aggregate task root (all retained jobs).
    Disk free is independently measured on the actual output filesystem. The
    reserve protects disk headroom and does not consume the logical quota.
    An unknown forecast is shown as unknown; only its reserve is checked.
    """
    used = max(0, int(task_usage_bytes))
    limit = None if task_limit_bytes is None else max(0, int(task_limit_bytes))
    required = estimate.additional_bytes
    reserve = max(0, int(reserve_bytes))
    if limit is not None and used + (required or 0) > limit:
        raise StoragePreflightError("disk_budget_insufficient")
    if free_bytes is None:
        path = Path(output_dir).absolute()
        try:
            while not path.exists() and path.parent != path:
                path = path.parent
            free_bytes = shutil.disk_usage(path).free
        except (OSError, ValueError):
            raise StoragePreflightError("disk_space_unknown") from None
    try:
        free = max(0, int(free_bytes))
    except (ValueError, TypeError, OverflowError):
        raise StoragePreflightError("disk_space_unknown") from None
    if free < (required or 0) + reserve:
        raise StoragePreflightError("disk_space_insufficient")
    return {**estimate.as_dict(), "required_bytes": required, "free_bytes": free,
            "reserve_bytes": reserve, "task_usage_bytes": used,
            "task_limit_bytes": limit}
