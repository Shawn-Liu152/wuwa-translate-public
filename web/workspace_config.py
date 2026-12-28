"""Select a dedicated task directory at startup without moving old tasks."""
from __future__ import annotations

import json
import os
from pathlib import Path

from web.job_storage import atomic_json
from web.workspace_paths import checked_path, is_reparse


def resolve_task_root(project_root: Path, value: str | Path | None = None, *, validate_only: bool = False) -> Path:
    project = project_root.resolve()
    raw = os.getenv('SUBTITLE_TASK_ROOT', '') if value is None else str(value)
    legacy = project / 'download'
    if not raw.strip():
        checked_path(legacy, legacy)
        if not validate_only:
            legacy.mkdir(parents=True, exist_ok=True)
        return legacy
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise ValueError('任务存储目录必须是绝对路径')
    candidate = Path(os.path.abspath(candidate))
    if candidate == Path(candidate.anchor) or candidate == project:
        raise ValueError('请指定专用任务文件夹，不能使用磁盘或项目根目录')
    if candidate.is_relative_to(project) and candidate != legacy:
        raise ValueError('项目内任务存储目录只能使用 download，外置存储请选择专用文件夹')
    for parent in [*reversed(candidate.parents), candidate]:
        try:
            if is_reparse(parent.lstat()):
                raise ValueError('任务存储目录不能包含联接或符号链接')
        except FileNotFoundError:
            continue
    if candidate == legacy:
        if not validate_only:
            candidate.mkdir(parents=True, exist_ok=True)
        return candidate
    marker = candidate / '.subtitle-task-root.json'
    expected = {'version': 1, 'application': 'subtitle-workbench', 'project_root': str(project)}
    if candidate.exists():
        if not candidate.is_dir():
            raise ValueError('任务存储位置不是文件夹')
        checked_path(candidate, marker)
        if marker.exists():
            if marker.stat().st_size > 4096:
                raise ValueError('任务存储目录标记无效')
            try:
                actual = json.loads(marker.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                raise ValueError('任务存储目录标记无效') from None
            if actual != expected:
                raise ValueError('任务存储目录不属于当前工作台')
        elif any(candidate.iterdir()):
            raise ValueError('外置任务目录必须是空文件夹或当前工作台的专用任务目录')
    if validate_only:
        return candidate
    candidate.mkdir(parents=True, exist_ok=True)
    checked_path(candidate, marker)
    if not marker.exists():
        atomic_json(marker, expected)
    return candidate
