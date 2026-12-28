"""Bounded in-process cache of the verified video prefix of a burn fingerprint.

The byte-for-byte fingerprint stays compatible with old exports. Subtitles are
always read; changed or replaced video files invalidate the cached hash state.
Nothing is persisted or treated as verified across a process restart.
"""
import hashlib
import os
import threading
from collections import OrderedDict
from pathlib import Path


def _signature(path: Path):
    if path.is_symlink():
        raise ValueError("Unsafe media fingerprint input")
    stat = path.stat()
    return (os.path.normcase(str(path.resolve())), stat.st_dev, stat.st_ino,
            stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


class MediaFingerprintCache:
    def __init__(self, max_entries=4):
        self._prefixes = OrderedDict()
        self._max_entries = max_entries
        self._lock = threading.RLock()

    def fingerprint(self, video: Path, subtitle: Path, prefix: bytes) -> str:
        with self._lock:
            signature = _signature(video)
            key = (signature, prefix)
            cached = self._prefixes.get(key)
            if cached is None:
                cached = hashlib.sha256(prefix)
                with video.open("rb") as handle:
                    # Reject replacement between stat and open, including a
                    # path race that would otherwise cache different bytes.
                    opened = os.fstat(handle.fileno())
                    # Windows Python versions differ in ctime semantics for
                    # stat versus fstat. Compare handle identity/size/mtime;
                    # compare the full path signature before and after reading.
                    if (opened.st_dev, opened.st_ino, opened.st_size,
                            opened.st_mtime_ns) != signature[1:5]:
                        raise ValueError("Media changed during fingerprint")
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        cached.update(chunk)
                if _signature(video) != signature:
                    raise ValueError("Media changed during fingerprint")
                cached.update(b"\0")
                # Retain only the latest version for a path; no stale version
                # can be restored simply by changing a timestamp back.
                for previous in list(self._prefixes):
                    if previous[0][0] == signature[0]:
                        self._prefixes.pop(previous)
                self._prefixes[key] = cached
                while len(self._prefixes) > self._max_entries:
                    self._prefixes.popitem(last=False)
            else:
                self._prefixes.move_to_end(key)
            digest = cached.copy()
            subtitle_signature = _signature(subtitle)
            with subtitle.open("rb") as handle:
                opened = os.fstat(handle.fileno())
                if (opened.st_dev, opened.st_ino, opened.st_size,
                        opened.st_mtime_ns) != subtitle_signature[1:5]:
                    raise ValueError("Subtitle changed during fingerprint")
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            if _signature(subtitle) != subtitle_signature or _signature(video) != signature:
                raise ValueError("Burn inputs changed during fingerprint")
            digest.update(b"\0")
            return f"sha256:{digest.hexdigest()}"
