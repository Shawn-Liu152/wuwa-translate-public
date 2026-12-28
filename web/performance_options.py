"""Bounded, non-secret task performance controls."""
from __future__ import annotations

import math

PERFORMANCE_DEFAULTS = {
    'translation_parallelism': 3, 'fragment_concurrency': 3,
    'segment_pipeline': False, 'segment_seconds': 900, 'max_part_gb': 16,
    'burn_profile': 'balanced', 'hardware_decode': False,
}


def normalize_performance_options(raw, *, strict=False):
    result = dict(PERFORMANCE_DEFAULTS)
    for key, default in result.items():
        if key not in raw:
            continue
        value = raw[key]
        if key in {'segment_pipeline', 'hardware_decode'}:
            valid = isinstance(value, bool)
        elif key == 'burn_profile':
            valid = isinstance(value, str) and value in {'balanced', 'fast'}
        elif key == 'max_part_gb':
            valid = (isinstance(value, (int, float)) and not isinstance(value, bool)
                     and math.isfinite(value) and 1 <= value <= 16)
        else:
            bounds = {'translation_parallelism': (1, 8), 'fragment_concurrency': (1, 8),
                      'segment_seconds': (300, 1800)}
            low, high = bounds[key]
            valid = isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
        if not valid:
            if strict:
                raise ValueError(f'性能设置 {key} 无效')
            continue
        result[key] = value
    return result
