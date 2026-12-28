"""Task paths never follow symlinks or Windows reparse points (including junctions).

Checks are repeated at access boundaries. They are not a filesystem sandbox:
an adversary who can swap directory entries concurrently needs OS permissions
to be removed; Python pathname checks cannot provide an atomic openat on Windows.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path


PATH_MESSAGE = "任务文件路径包含联接或超出工作目录，请移走联接后重试"


def is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def checked_path(root: Path, value: str | Path) -> Path:
    """Keep the lexical root and reject every existing redirecting component."""
    root = Path(os.path.abspath(root))
    raw = Path(value)
    candidate = Path(os.path.abspath(raw if raw.is_absolute() else root / raw))
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        raise ValueError(PATH_MESSAGE) from None
    current = root
    for part in (None, *relative.parts):
        if part is not None:
            current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if is_reparse(info):
            raise ValueError(PATH_MESSAGE)
    # Existing ancestors of a configured root are trusted, but the root itself
    # and all task entries are checked above. Resolve only after those checks.
    try:
        candidate.resolve().relative_to(root.resolve())
    except (ValueError, RuntimeError):
        raise ValueError(PATH_MESSAGE) from None
    return candidate


def checked_tree(root: Path, *, reject_links: bool = True):
    """Yield ordinary files without ever descending through a reparse point."""
    root = checked_path(root, root)
    pending = [root]
    while pending:
        directory = pending.pop()
        checked_path(root, directory)
        try:
            entries = list(directory.iterdir())
        except FileNotFoundError:
            continue
        for path in entries:
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if is_reparse(info):
                if reject_links:
                    raise ValueError(PATH_MESSAGE)
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                yield path, info


def tree_bytes(root: Path) -> int:
    return sum(info.st_size for _, info in checked_tree(root, reject_links=False))
