"""Validate the local compressed range receipt; never treat preroll as a cut."""
import json
import math
from pathlib import Path
from pipeline.subtitle_burner import MediaTrim
from pipeline.video_range import normalize_range

PREPARED_RANGE = 'compressed-range-v1'


def preparation_allowed(options: dict) -> bool:
    return (options.get('media_preparation') == PREPARED_RANGE
            and bool(options.get('burn_after_translation'))
            and bool(options.get('clip_enabled'))
            and bool(options.get('download_video', True))
            and options.get('reference_strategy') == 'youtube'
            and not options.get('local_whisper'))


def load_prepared_range(video: Path, receipt: Path, options: dict) -> tuple[MediaTrim, bytes]:
    """Bind a small persisted receipt to current job range and source bytes."""
    if (video.is_symlink() or receipt.is_symlink() or not receipt.is_file()
            or receipt.stat().st_size > 65536):
        raise ValueError('片段准备记录不可用，请重新下载视频')
    try:
        value = json.loads(receipt.read_text(encoding='utf-8'))
        if value.get('kind') != PREPARED_RANGE or value.get('schema_version') != 1:
            raise ValueError
        numeric = [value[key] for key in ('original_start_seconds', 'exact_duration_seconds',
                   'requested_end_seconds', 'source_duration_seconds')]
        if any(isinstance(n, bool) or not isinstance(n, (int, float))
               or not math.isfinite(n) for n in numeric):
            raise ValueError
        start, duration, end, source_duration = numeric
        scope = normalize_range(options)
        if (not scope['clip_enabled'] or abs(start - scope['clip_start_ms']/1000) > .001
                or (scope['clip_end_ms'] is not None and abs(end - scope['clip_end_ms']/1000) > .001)
                or source_duration <= start or end > source_duration + .05
                or abs(end - start - duration) > .05
                or type(value.get('prepared_bytes')) is not int
                or value['prepared_bytes'] != video.stat().st_size):
            raise ValueError
        trim = MediaTrim(start, duration)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise ValueError('片段准备记录与当前范围不一致，请重新下载视频') from None
    # Include all safe receipt data in the delivery binding. Changes invalidate
    # completed exports; hashing the large video stays with the existing cache.
    binding = json.dumps(value, sort_keys=True, ensure_ascii=False,
                         separators=(',', ':'), allow_nan=False).encode('utf-8')
    return trim, binding
