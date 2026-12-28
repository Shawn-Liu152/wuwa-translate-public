"""Version-bound processing segments and lossless size-limited MP4 delivery.

This module never grants review permission: callers must check review/generation
immediately before encoding and publishing. Times here are file presentation
times (MP4 edit lists are applied), not raw sample composition timestamps.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import math
import os
import shutil
import struct
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Sequence

from pipeline.parser.srt_parser import Subtitle, ms_to_timestamp, save_srt, timestamp_to_ms


@dataclass(frozen=True)
class ProcessingSegment:
    index: int
    start_seconds: float
    end_seconds: float
    source_ids: tuple[int, ...]

    def __post_init__(self):
        if (isinstance(self.index, bool) or not isinstance(self.index, int) or self.index < 1
                or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)
                       for x in (self.start_seconds, self.end_seconds))
                or self.start_seconds < 0 or self.end_seconds <= self.start_seconds
                or len(set(self.source_ids)) != len(self.source_ids)):
            raise ValueError("Invalid processing segment")

    @property
    def duration_seconds(self):
        return self.end_seconds - self.start_seconds


def plan_processing_segments(subtitles: Sequence[Subtitle], start_seconds: float,
                             end_seconds: float, target_seconds: float = 900) -> list[ProcessingSegment]:
    if (not all(math.isfinite(x) for x in (start_seconds, end_seconds, target_seconds))
            or start_seconds < 0 or end_seconds <= start_seconds or target_seconds <= 0):
        raise ValueError("Invalid processing range")
    cues = [(timestamp_to_ms(s.start) / 1000, timestamp_to_ms(s.end) / 1000, s.id)
            for s in subtitles]
    if len({s.id for s in subtitles}) != len(subtitles) or any(b <= a for a, b, _ in cues):
        raise ValueError("Duplicate source IDs or invalid cue interval")
    boundaries = [start_seconds]
    while boundaries[-1] + target_seconds < end_seconds:
        cut = boundaries[-1] + target_seconds
        # Move right until the entire overlapping cue cluster has ended.
        while True:
            ends = [b for a, b, _ in cues if a < cut < b]
            if not ends:
                break
            cut = max(ends)
        if cut >= end_seconds:
            break
        boundaries.append(cut)
    boundaries.append(end_seconds)
    return [ProcessingSegment(i + 1, a, b,
            tuple(sid for ca, cb, sid in cues if ca < b and cb > a))
            for i, (a, b) in enumerate(zip(boundaries, boundaries[1:]))]


def extract_segment_srt(subtitles: Sequence[Subtitle], segment: ProcessingSegment,
                        output_path: Path) -> list[Subtitle]:
    start, end = round(segment.start_seconds * 1000), round(segment.end_seconds * 1000)
    selected = [Subtitle(s.id, ms_to_timestamp(max(start, timestamp_to_ms(s.start)) - start),
                ms_to_timestamp(min(end, timestamp_to_ms(s.end)) - start), s.text)
                for s in subtitles if timestamp_to_ms(s.start) < end and timestamp_to_ms(s.end) > start]
    if tuple(s.id for s in selected) != tuple(segment.source_ids):
        raise ValueError("Segment source ID coverage changed")
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    save_srt(str(output_path), selected)
    return selected


def _sha(path: Path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def segment_input_fingerprint(video_path: Path, subtitle_path: Path, segment: ProcessingSegment,
                              *, generation, profile="balanced", hardware_decode=False) -> str:
    # Full media hash is unnecessary for every segment: bind identity/stat plus
    # index head/tail bytes; subtitle contents and generation bind edits exactly.
    video = Path(video_path).resolve(strict=True)
    stat = video.stat()
    digest = hashlib.sha256()
    with video.open("rb") as f:
        digest.update(f.read(1024 * 1024))
        f.seek(max(0, stat.st_size - 1024 * 1024))
        digest.update(f.read())
    payload = {"video": str(video), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
               "media_edges_sha256": digest.hexdigest(), "subtitle_sha256": _sha(subtitle_path),
               "segment": asdict(segment), "generation": generation, "profile": profile,
               "hardware_decode": hardware_decode, "encoding_contract": "concat-safe-v1"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_segment_receipt(receipt_path: Path, output_path: Path, input_fingerprint: str,
                          segment: ProcessingSegment, *, encoder: str) -> dict:
    output = Path(output_path)
    if output.is_symlink() or not output.is_file() or output.stat().st_size <= 0:
        raise ValueError("Invalid segment output")
    output = output.resolve(strict=True)
    receipt = {"schema_version": 1, "completed": True, "input_fingerprint": input_fingerprint,
               "segment": asdict(segment), "output_path": str(output),
               "output_bytes": output.stat().st_size, "output_sha256": _sha(output), "encoder": encoder}
    _atomic_json(Path(receipt_path), receipt)
    return receipt


def validate_segment_receipt(receipt_path: Path, output_path: Path, input_fingerprint: str) -> bool:
    try:
        receipt = json.loads(Path(receipt_path).read_text(encoding="utf-8"))
        output = Path(output_path)
        return bool(not output.is_symlink() and receipt.get("schema_version") == 1
                    and receipt.get("completed") is True
                    and receipt.get("input_fingerprint") == input_fingerprint
                    and receipt.get("output_path") == str(output.resolve(strict=True))
                    and receipt.get("output_bytes") == output.stat().st_size
                    and receipt.get("output_sha256") == _sha(output))
    except (OSError, ValueError, TypeError):
        return False


def _boxes(data):
    offset = 0
    while offset + 8 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        header = 8
        if size == 1:
            if offset + 16 > len(data):
                raise ValueError("Truncated extended MP4 box")
            size = struct.unpack_from(">Q", data, offset + 8)[0]
            header = 16
        if size == 0:
            size = len(data) - offset
        if size < header or offset + size > len(data):
            raise ValueError("Invalid MP4 box")
        yield kind, data[offset + header:offset + size]
        offset += size


def _child(data, kind):
    return next(body for name, body in _boxes(data) if name == kind)


def _moov(path):
    with Path(path).open("rb") as f:
        while True:
            head = f.read(8)
            if len(head) != 8:
                raise ValueError("MP4 needs a complete sample index")
            size, kind = struct.unpack(">I4s", head)
            header = 8
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
                header = 16
            if kind == b"moov":
                return f.read(size - header)
            if size < header:
                raise ValueError("Unsupported MP4 index")
            f.seek(size - header, 1)


def _has_faststart(path: Path) -> bool:
    """Return True when top-level moov precedes mdat (MP4 faststart)."""
    offset = 0
    size = path.stat().st_size
    moov_pos = mdat_pos = None
    with path.open("rb") as stream:
        while offset + 8 <= size:
            stream.seek(offset)
            header = stream.read(16)
            if len(header) < 8:
                break
            box_size, kind = struct.unpack(">I4s", header[:8])
            if box_size == 1 and len(header) >= 16:
                box_size = struct.unpack(">Q", header[8:16])[0]
            elif box_size == 0:
                box_size = size - offset
            if box_size < 8:
                break
            if kind == b"moov" and moov_pos is None:
                moov_pos = offset
            elif kind == b"mdat" and mdat_pos is None:
                mdat_pos = offset
            if moov_pos is not None and mdat_pos is not None:
                break
            offset += box_size
    return moov_pos is not None and (mdat_pos is None or moov_pos < mdat_pos)

def _edit_offset(trak, media_scale, movie_scale):
    """Map media PTS to movie PTS; reject rates/multiple media edits."""
    try:
        elst = _child(_child(trak, b"edts"), b"elst")
    except StopIteration:
        return 0.0
    count = struct.unpack_from(">I", elst, 4)[0]
    fmt = ">Qqhh" if elst[0] else ">Iihh"
    position, empty, offset = 8, 0.0, None
    for _ in range(count):
        duration, media_time, rate, fraction = struct.unpack_from(fmt, elst, position)
        position += struct.calcsize(fmt)
        if rate != 1 or fraction != 0:
            raise ValueError("Unsupported MP4 edit rate")
        if media_time == -1 and offset is None:
            empty += duration / movie_scale
        elif media_time >= 0 and offset is None:
            offset = empty - media_time / media_scale
        else:
            raise ValueError("Multiple MP4 media edits need explicit remux")
    return offset if offset is not None else 0.0


def _index_tracks(path, *, retain_samples=True):
    moov = _moov(path)
    mvhd = _child(moov, b"mvhd")
    movie_scale = struct.unpack_from(">I", mvhd, 20 if mvhd[0] else 12)[0]
    tracks = []
    for kind, trak in _boxes(moov):
        if kind != b"trak":
            continue
        mdia = _child(trak, b"mdia")
        handler = _child(mdia, b"hdlr")[8:12]
        if handler not in (b"vide", b"soun"):
            continue
        mdhd = _child(mdia, b"mdhd")
        scale = struct.unpack_from(">I", mdhd, 20 if mdhd[0] else 12)[0]
        stbl = _child(_child(mdia, b"minf"), b"stbl")
        stsz = _child(stbl, b"stsz")
        fixed, count = struct.unpack_from(">II", stsz, 4)
        sizes = [fixed] * count if fixed else [v[0] for v in struct.iter_unpack(">I", stsz[12:])]
        if len(sizes) != count or not count:
            raise ValueError("Incomplete/fragmented MP4 sample table")
        timing = [(n, delta) for n, delta in struct.iter_unpack(">II", _child(stbl, b"stts")[8:])]
        try:
            ctts = _child(stbl, b"ctts")
            offsets = list(struct.iter_unpack(">Ii" if ctts[0] else ">II", ctts[8:]))
        except StopIteration:
            offsets = [(count, 0)]
        try:
            keys = {v[0] for v in struct.iter_unpack(">I", _child(stbl, b"stss")[8:])}
        except StopIteration:
            keys = set(range(1, count + 1))
        edit = _edit_offset(trak, scale, movie_scale)
        ti = oi = dts = 0
        tl, delta = timing[0]
        ol, composition = offsets[0]
        samples, keyframes = [], []
        for number, size in enumerate(sizes, 1):
            pts = (dts + composition) / scale + edit
            if retain_samples:
                samples.append((pts, size))
            if retain_samples and handler == b"vide" and number in keys:
                keyframes.append((pts, number))
            dts += delta
            tl -= 1; ol -= 1
            if not tl and ti + 1 < len(timing):
                ti += 1; tl, delta = timing[ti]
            if not ol and oi + 1 < len(offsets):
                oi += 1; ol, composition = offsets[oi]
        tracks.append({"handler": handler, "samples": samples, "keyframes": keyframes,
                       "edit_offset_seconds": edit, "count": count})
    return tracks


def _probe(path, ffprobe_path="ffprobe"):
    result = subprocess.run([ffprobe_path, "-v", "error", "-show_entries",
        "format=duration,size:stream=index,codec_type,codec_name,profile,level,width,height,pix_fmt,r_frame_rate,avg_frame_rate,time_base,duration,start_time,nb_frames,sample_rate,channels",
        "-of", "json", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    if result.returncode:
        raise ValueError("Media probe failed")
    return json.loads(result.stdout)


def plan_size_parts(source: Path, max_bytes: int = 16_000_000_000,
                    safety_margin: float = .04, *, ffprobe_path="ffprobe") -> dict:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 0 < max_bytes <= 16_000_000_000:
        raise ValueError("Part byte limit must be a positive integer <= 16 decimal GB")
    if not 0 < safety_margin < .5:
        raise ValueError("Invalid size reserve")
    source = Path(source).resolve(strict=True)
    info = _probe(source, ffprobe_path)
    duration = float(info["format"]["duration"])
    size_bytes = source.stat().st_size
    single = size_bytes < max_bytes * (1 - safety_margin)
    # Still parse every track and validate the sample tables for a single part.
    tracks = _index_tracks(source, retain_samples=not single)
    if source.stat().st_size != size_bytes:
        raise ValueError("Media size changed while indexing")
    video = next(t for t in tracks if t["handler"] == b"vide")
    # Actual sample bytes from every A/V track, plus uniformly reserved mux index.
    samples = sorted(sample for track in tracks for sample in track["samples"])
    pts, cumulative = [], [0]
    for stamp, size in samples:
        pts.append(stamp); cumulative.append(cumulative[-1] + size)
    overhead = max(0, source.stat().st_size - cumulative[-1])
    candidates = [(0.0, 0.0, 1)]
    for stamp, number in video["keyframes"]:
        if 0 < stamp < duration:
            size = cumulative[bisect.bisect_left(pts, stamp)] + overhead * stamp / duration
            candidates.append((stamp, size, number))
    candidates.append((duration, float(source.stat().st_size), video["count"] + 1))
    candidates.sort()
    budget = max_bytes * (1 - safety_margin)
    count = max(1, math.ceil(source.stat().st_size / budget))
    while count <= len(candidates) - 1:
        chosen = [candidates[0]]
        for part in range(1, count):
            target = source.stat().st_size * part / count
            eligible = [c for c in candidates[1:-1] if c[0] > chosen[-1][0]
                        and c[1] - chosen[-1][1] < budget]
            if not eligible:
                break
            chosen.append(min(eligible, key=lambda c: abs(c[1] - target)))
        chosen.append(candidates[-1])
        if len(chosen) == count + 1 and all(b[1] - a[1] < budget for a, b in zip(chosen, chosen[1:])):
            return {"schema_version": 1, "source": str(source), "source_bytes": source.stat().st_size,
                    "source_mtime_ns": source.stat().st_mtime_ns, "source_info": info,
                    "max_bytes": max_bytes, "safety_margin": safety_margin,
                    "edit_offsets": [t["edit_offset_seconds"] for t in tracks],
                    "cuts_seconds": [c[0] for c in chosen[1:-1]],
                    "parts": [{"part": i + 1, "start_seconds": a[0], "end_seconds": b[0],
                               "estimated_bytes": round(b[1] - a[1]), "first_video_sample": a[2]}
                              for i, (a, b) in enumerate(zip(chosen, chosen[1:]))]}
        count += 1
    raise ValueError("No keyframe split fits requested byte limit and reserve")


def _run_cancelled(command, cwd, cancel_check):
    if cancel_check():
        raise RuntimeError("media_cancelled")
    with (cwd / "ffmpeg.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            while process.poll() is None:
                if cancel_check():
                    raise RuntimeError("media_cancelled")
                time.sleep(.1)
            if process.returncode:
                raise RuntimeError("Media stream copy failed; see private ffmpeg.log")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill(); process.wait()


def split_file_signature(path: Path) -> list[int]:
    """Local cache identity, not a content hash or delivery permission."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Unsafe split cache input')
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def load_split_receipt(source: Path, destination: Path, max_bytes: int,
                       *, cancel_check: Callable[[], bool] | None = None) -> dict | None:
    """Reuse only a complete local split whose recorded file identities match.

    Legacy receipts have no observed file identities and are left untouched.
    The caller must independently validate the assembly and current review.
    """
    cancelled = cancel_check or (lambda: False)
    if cancelled():
        raise RuntimeError('media_cancelled')
    try:
        if type(max_bytes) is not int or not 0 < max_bytes <= 16_000_000_000:
            return None
        source, destination = Path(source), Path(destination)
        if destination.is_symlink() or not destination.is_dir():
            return None
        record = destination/'split-receipt.json'
        if record.is_symlink() or record.stat().st_size > 4*1024**2:
            return None
        value = json.loads(record.read_text(encoding='utf-8'))
        if (not isinstance(value, dict) or type(value.get('schema_version')) is not int
                or value.get('schema_version') != 2
                or value.get('completed') is not True
                or value.get('method') != 'keyframe_stream_copy' or value.get('scope') != 'media_only'):
            return None
        plan, parts = value['plan'], value['parts']
        signature = split_file_signature(source)
        if (not isinstance(plan, dict) or not isinstance(parts, list) or not parts
                or plan.get('source') != str(source.resolve(strict=True))
                or type(plan.get('max_bytes')) is not int or plan['max_bytes'] != max_bytes
                or value.get('source_file_signature') != signature
                or plan.get('source_bytes') != signature[2]
                or plan.get('source_mtime_ns') != signature[3]
                or len(parts) != len(plan['parts']) or not value.get('frame_coverage')):
            return None
        snapshots = []
        for index, item in enumerate(parts, 1):
            if cancelled():
                raise RuntimeError('media_cancelled')
            if not isinstance(item, dict) or item.get('file') != f'part{index:03d}.mp4':
                return None
            path = destination/item['file']
            observed = split_file_signature(path)
            if (path.resolve(strict=True).parent != destination.resolve(strict=True)
                    or type(item.get('bytes')) is not int
                    or not 0 < item['bytes'] < max_bytes or observed[2] != item['bytes']
                    or item.get('file_signature') != observed):
                return None
            snapshots.append((path, observed))
        if split_file_signature(source) != signature:
            return None
        if any(split_file_signature(path) != observed for path, observed in snapshots):
            return None
        return value
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def split_by_size(source: Path, destination: Path, max_bytes: int = 16_000_000_000,
                   *, safety_margin=.04, ffmpeg_path="ffmpeg", ffprobe_path="ffprobe",
                   cancel_check: Callable[[], bool] | None = None) -> dict:
    """No encoding. Publish an entire verified directory with a single rename."""
    cancelled = cancel_check or (lambda: False)
    destination = Path(destination).absolute()
    if destination.exists():
        raise FileExistsError("Delivery directory already exists")
    if cancelled():
        raise RuntimeError("media_cancelled")
    source_signature = split_file_signature(source)
    plan = plan_size_parts(source, max_bytes, safety_margin, ffprobe_path=ffprobe_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(destination.parent).free < plan["source_bytes"] + 128 * 1024**2:
        raise RuntimeError("disk_space_insufficient")
    staging = destination.parent / (".split-" + uuid.uuid4().hex)
    staging.mkdir()
    began = time.monotonic()
    try:
        single_part_direct = False
        if not plan["cuts_seconds"] and _has_faststart(Path(source)):
            target_part = staging / "part001.mp4"
            src_resolved = Path(source).resolve()
            try:
                os.link(src_resolved, target_part)
            except OSError:
                shutil.copy2(src_resolved, target_part)
            single_part_direct = True
        else:
            command = [ffmpeg_path, "-hide_banner", "-nostdin", "-n", "-loglevel", "warning",
                       "-i", str(Path(source).resolve()), "-map", "0:v:0", "-map", "0:a?", "-c", "copy"]
            if plan["cuts_seconds"]:
                command += ["-f", "segment", "-segment_times", ",".join(f"{t:.9f}" for t in plan["cuts_seconds"]),
                            "-segment_time_delta", "0.000001", "-segment_start_number", "1",
                            "-reset_timestamps", "1", "-segment_format", "mp4",
                            "-segment_format_options", "movflags=+faststart", str(staging / "part%03d.mp4")]
            else:
                command += ["-movflags", "+faststart", str(staging / "part001.mp4")]
            _run_cancelled(command, staging, cancelled)
        files = sorted(staging.glob("part*.mp4"))
        if len(files) != len(plan["parts"]):
            raise ValueError("Unexpected part count")
        source_streams = [s for s in plan["source_info"]["streams"]
                          if s["codec_type"] in ("video", "audio")]
        reports = []
        for path in files:
            if cancelled():
                raise RuntimeError("media_cancelled")
            info = plan["source_info"] if single_part_direct else _probe(path, ffprobe_path)
            if not 0 < path.stat().st_size < max_bytes:
                raise ValueError("Part exceeds strict byte limit")
            if len(info["streams"]) != len(source_streams):
                raise ValueError("Stream coverage changed")
            for actual, expected in zip(info["streams"], source_streams):
                keys = ("codec_type", "codec_name", "width", "height", "pix_fmt", "r_frame_rate", "sample_rate", "channels")
                if any(actual.get(k) != expected.get(k) for k in keys):
                    raise ValueError("Part codec/resolution/frame rate changed")
                if float(actual.get("duration", 0)) <= 0:
                    raise ValueError("Invalid part duration")
            reports.append({"file": path.name, "bytes": path.stat().st_size, "probe": info,
                            "file_signature": split_file_signature(path)})
        coverage = []
        for index, stream in enumerate(source_streams):
            expected = int(stream["nb_frames"])
            actual = sum(int(r["probe"]["streams"][index]["nb_frames"]) for r in reports)
            if actual != expected:
                raise ValueError("Audio/video sample coverage mismatch")
            if abs(sum(float(r["probe"]["streams"][index]["duration"]) for r in reports)
                   - float(stream["duration"])) > .1 * len(reports):
                raise ValueError("Audio/video duration coverage mismatch")
            coverage.append({"type": stream["codec_type"], "source_frames": expected, "parts_frames": actual})
        stat = Path(source).stat()
        if (stat.st_size != plan["source_bytes"] or stat.st_mtime_ns != plan["source_mtime_ns"]
                or split_file_signature(source) != source_signature):
            raise ValueError("Source changed during split")
        receipt = {"schema_version": 2, "completed": True, "method": "keyframe_stream_copy", "scope": "media_only",
                   "source_file_signature": source_signature,
                   "elapsed_seconds": time.monotonic() - began, "plan": plan,
                   "frame_coverage": coverage, "parts": reports}
        _atomic_json(staging / "split-receipt.json", receipt)
        if cancelled():
            raise RuntimeError("media_cancelled")
        # rename fails when destination exists on Windows; check also for POSIX.
        if destination.exists():
            raise FileExistsError("Delivery directory already exists")
        staging.rename(destination)
        return receipt
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def concat_segments(paths: Sequence[Path], destination: Path, *, ffmpeg_path="ffmpeg",
                    ffprobe_path="ffprobe", cancel_check=None) -> dict:
    """Copy video frames; join decoded audio once to remove per-segment AAC padding.

    Each audio interval follows its video's presentation duration. Intermediate
    AAC priming is discarded by the decoder/edit list rather than accumulating
    at every boundary. Final AAC encoding introduces a single priming interval.
    """
    cancelled = cancel_check or (lambda: False)
    destination = Path(destination).absolute()
    if destination.exists():
        raise FileExistsError("Concat output exists")
    if not paths:
        raise ValueError("No segments")
    if cancelled():
        raise RuntimeError("media_cancelled")
    inputs = [Path(p).resolve(strict=True) for p in paths]
    infos = [_probe(p, ffprobe_path) for p in inputs]
    keys = ("codec_type", "codec_name", "profile", "level", "width", "height", "pix_fmt",
            "r_frame_rate", "time_base", "sample_rate", "channels")
    reference = infos[0]["streams"]
    if any(s["codec_type"] not in ("video", "audio") for s in reference):
        raise ValueError("Concat supports audio/video streams only")
    for info in infos:
        if len(info["streams"]) != len(reference) or any(
                any(a.get(k) != b.get(k) for k in keys)
                for a, b in zip(info["streams"], reference)):
            raise ValueError("Segments do not share encoding parameters")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if len(inputs) == 1 and _has_faststart(inputs[0]):
        began = time.monotonic()
        info = infos[0]
        video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
        audio_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
        if video is not None:
            expected_duration = float(video["duration"])
            ok_single = True
            coverage = []
            for stream in info["streams"]:
                is_video = stream["codec_type"] == "video"
                tolerance = .017 if is_video else 1024 / int(stream["sample_rate"]) + .001
                if (abs(float(stream["duration"]) - expected_duration) > tolerance
                        or abs(float(stream.get("start_time", 0))) > tolerance):
                    ok_single = False
                    break
                coverage.append({
                    "type": stream["codec_type"],
                    "frames": int(stream["nb_frames"]),
                    "expected_video_frames": int(video["nb_frames"]) if is_video else None,
                    "duration_seconds": float(stream["duration"]),
                })
            if ok_single:
                if cancelled():
                    raise RuntimeError("media_cancelled")
                try:
                    os.link(inputs[0], destination)
                except FileExistsError:
                    raise
                except OSError:
                    temp_dest = destination.with_name(f".single-{uuid.uuid4().hex}.tmp.mp4")
                    try:
                        shutil.copy2(inputs[0], temp_dest)
                        if cancelled():
                            raise RuntimeError("media_cancelled")
                        if os.name == "nt":
                            temp_dest.rename(destination)
                        else:
                            os.link(temp_dest, destination)
                    finally:
                        if temp_dest.exists():
                            temp_dest.unlink()
                return {
                    "completed": True,
                    "scope": "media_only",
                    "method": "single_segment_passthrough",
                    "elapsed_seconds": time.monotonic() - began,
                    "frame_coverage": coverage,
                    "probe": info,
                }
    staging = destination.parent / (".concat-" + uuid.uuid4().hex)
    staging.mkdir()
    began = time.monotonic()
    try:
        lines = ["ffconcat version 1.0"]
        staged_inputs, durations = [], []
        for i, (path, info) in enumerate(zip(inputs, infos)):
            # Controlled staging names avoid concat protocol/path quoting risks.
            staged = staging / f"input{i:04d}.mp4"
            try:
                os.link(path, staged)
            except OSError:
                shutil.copyfile(path, staged)
            video = next(s for s in info["streams"] if s["codec_type"] == "video")
            staged_inputs.append(staged)
            durations.append(float(video['duration']))
            lines.extend([f"file '{staged.name}'", f"duration {float(video['duration']):.9f}"])
        listing = staging / "segments.ffconcat"
        listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
        output = staging / "output.mp4"
        command = [ffmpeg_path, "-hide_banner", "-nostdin", "-n", "-loglevel", "warning",
                   "-copyts", "-f", "concat", "-safe", "1", "-i", str(listing)]
        audio_streams = [s for s in reference if s["codec_type"] == "audio"]
        filters = []
        if audio_streams:
            for path in staged_inputs:
                command.extend(["-i", str(path)])
            for a, stream in enumerate(audio_streams):
                labels = []
                for i, duration in enumerate(durations):
                    label = f"a{a}s{i}"
                    filters.append(f"[{i+1}:a:{a}]atrim=start=0:end={duration:.9f},"
                                   f"asetpts=PTS-STARTPTS[{label}]")
                    labels.append(f"[{label}]")
                filters.append("".join(labels) + f"concat=n={len(inputs)}:v=0:a=1[out{a}]")
            command.extend(["-filter_complex", ";".join(filters)])
        command.extend(["-map", "0:v:0", "-c:v", "copy"])
        for a in range(len(audio_streams)):
            command.extend(["-map", f"[out{a}]"])
        if audio_streams:
            command.extend(["-c:a", "aac", "-b:a", "192k"])
        command.extend(["-avoid_negative_ts", "disabled", "-movflags", "+faststart", str(output)])
        _run_cancelled(command, staging, cancelled)
        log = (staging / "ffmpeg.log").read_text(encoding="utf-8", errors="replace").lower()
        if any(s in log for s in ("non-monoton", "invalid dts", "out of order")):
            raise ValueError("Concat needs timestamp correction; refusing publication")
        result = _probe(output, ffprobe_path)
        coverage = []
        expected_duration = sum(durations)
        if len(result["streams"]) != 1 + len(audio_streams):
            raise ValueError("Concat stream coverage mismatch")
        for stream in result["streams"]:
            is_video = stream["codec_type"] == "video"
            expected = sum(int(next(s for s in info["streams"] if s["codec_type"] == "video")["nb_frames"])
                           for info in infos) if is_video else None
            if is_video and int(stream["nb_frames"]) != expected:
                raise ValueError("Concat frame coverage mismatch")
            tolerance = .017 if is_video else 1024 / int(stream["sample_rate"]) + .001
            if (abs(float(stream["duration"]) - expected_duration) > tolerance
                    or abs(float(stream.get("start_time", 0))) > tolerance):
                raise ValueError("Concat duration changed at audio/video boundary")
            coverage.append({"type": stream["codec_type"], "frames": int(stream["nb_frames"]),
                             "expected_video_frames": expected, "duration_seconds": float(stream["duration"])})
        if cancelled():
            raise RuntimeError("media_cancelled")
        receipt = {"completed": True, "scope": "media_only", "method": "concat_video_copy_audio_once",
                   "elapsed_seconds": time.monotonic() - began, "frame_coverage": coverage,
                   "probe": result}
        # On Windows rename publishes atomically and rejects an existing path.
        if os.name == "nt":
            output.rename(destination)
        else:
            os.link(output, destination)
        return receipt
    finally:
        shutil.rmtree(staging)
