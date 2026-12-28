"""Actual local media bounds; caption and website duration are never proof."""
from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

from pipeline.parser.srt_parser import Subtitle, ms_to_timestamp, timestamp_to_ms


def probe_media_duration_ms(video, *, ffprobe_path=None):
    """Return a finite local format duration, or unknown without guessing."""
    if not video:
        return None
    path = Path(video)
    executable = ffprobe_path or shutil.which('ffprobe')
    if not executable or not path.is_file() or path.is_symlink():
        return None
    try:
        result = subprocess.run([str(executable), '-v', 'error', '-show_entries',
            'format=duration', '-of', 'json', str(path)], capture_output=True,
            text=True, encoding='utf-8', errors='replace', timeout=15, check=False)
        if result.returncode:
            return None
        raw = json.loads(result.stdout)['format']['duration']
        if isinstance(raw, bool):
            return None
        duration = float(raw)
        if not math.isfinite(duration) or duration <= 0:
            return None
        # Floor prevents the millisecond SRT end from extending beyond media.
        return math.floor(duration * 1000 + 1e-7) or None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        return None


def constrain_media_end(subtitles, media_end_ms):
    """Preserve all semantic words; reject a wholly unavailable cue window.

    This operates on copies and cannot rewrite source/canonical evidence.
    Unknown bounds preserve the timeline and cannot certify media delivery.
    """
    if media_end_ms is not None and (type(media_end_ms) is not int or media_end_ms <= 0):
        raise ValueError('实际媒体结束时间无效')
    rows = []
    for cue in subtitles:
        start, end = timestamp_to_ms(cue.start), timestamp_to_ms(cue.end)
        if media_end_ms is not None:
            if start >= media_end_ms:
                raise ValueError(f'字幕 #{cue.id} 起点已超出实际媒体，请核对来源与时轴')
            end = min(end, media_end_ms)
        rows.append(Subtitle(cue.id, cue.start, ms_to_timestamp(end), cue.text))
    return rows
