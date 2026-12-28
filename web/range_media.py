"""Bounded closed-Range transport for seekable HTTP MP4 clip downloads.

Only the private yt-dlp metadata carries URLs and authentication headers. This
module never writes it, and FFmpeg receives authenticated loopback URLs only.
Unsupported protocols return None so the caller can retain its yt-dlp path.
"""
from __future__ import annotations
import concurrent.futures as futures
from contextlib import contextmanager
import hashlib
import json
import math
import logging
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit

import httpx
from pipeline.pipeline_manifest import PipelineCancelled
from pipeline.subtitle_burner import EncoderChoice, select_encoder, hardware_startup_failure

BLOCK_BYTES = 4 * 1024**2
PREPARE_PREROLL_BUDGET_SECONDS = 30.0
MAX_CDN_REDIRECTS = 2


def _allowed_redirect(url):
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').lower()
        return (parsed.scheme == 'https' and (host == 'googlevideo.com' or host.endswith('.googlevideo.com'))
            and parsed.port in (None, 443) and parsed.username is None and parsed.password is None)
    except ValueError:
        return False


def _local_relay_child_env():
    # These tools read only loopback relay URLs or local files. Remote CDN
    # traffic remains HTTPX's explicitly configured proxy, in this process.
    env = {key:value for key,value in os.environ.items() if key.lower() not in
        {'http_proxy','https_proxy','all_proxy','ws_proxy','wss_proxy','no_proxy'}}
    env['NO_PROXY'] = '127.0.0.1,localhost'
    return env

# HTTPX INFO records include the signed URL and HTTPcore DEBUG traces can
# contain headers. Silence only this transport's active thread, leaving other
# requests and the workbench's safe progress/error logging unchanged.
_PRIVATE_HTTP = threading.local()


class _PrivateHttpLogFilter(logging.Filter):
    def filter(self, record):
        return not getattr(_PRIVATE_HTTP, 'active', False)


for _logger_name in ('httpx','httpcore.connection','httpcore.http11',
        'httpcore.http2','httpcore.proxy','httpcore.socks'):
    logging.getLogger(_logger_name).addFilter(_PrivateHttpLogFilter())


@contextmanager
def _private_http_logging():
    previous=getattr(_PRIVATE_HTTP,'active',False)
    _PRIVATE_HTTP.active=True
    try: yield
    finally: _PRIVATE_HTTP.active=previous


class RangeMediaError(RuntimeError):
    def __init__(self, error_code: str):
        self.error_code = error_code
        self.partial_path: Path | None = None
        super().__init__(f"片段下载失败（{error_code}），可稍后重试")


@dataclass(frozen=True)
class HttpMediaSource:
    name: str
    url: str = field(repr=False)
    filesize: int
    format_id: str
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    width: int = 0
    height: int = 0
    fps: float = 0
    tbr: float = 0
    contains_audio: bool = False


@dataclass(frozen=True)
class RangeMediaResult:
    video_path: Path
    duration_seconds: float
    encoder: str
    safe_metrics: dict


def select_http_mp4_sources(info: dict, max_height: int | None) -> dict[str, HttpMediaSource] | None:
    if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
        return None
    def supported(row):
        url = str(row.get("url", "")); parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        # The workbench's input is YouTube. Restrict private transport metadata
        # to its CDN, including each selected stream; do not create an SSRF path.
        allowed = host == "googlevideo.com" or host.endswith(".googlevideo.com")
        headers={**info.get('http_headers',{}),**row.get('http_headers',{})}
        plaintext_credentials=parsed.scheme=='http' and any(str(k).lower()
            in {'cookie','authorization','proxy-authorization'} for k in headers)
        return (allowed and not plaintext_credentials and parsed.scheme in {"http", "https"} and not parsed.username
            and not parsed.password and row.get("protocol") in {"http", "https"}
            and not row.get("fragments") and row.get("ext") in {"mp4", "m4a"}
            and isinstance(row.get("filesize"), int) and 0 < row["filesize"] < 100 * 1024**3)
    formats = [r for r in info.get("formats", []) if isinstance(r, dict) and supported(r)]
    video_rows = [r for r in formats if str(r.get("vcodec", "")).startswith(("avc1", "h264"))
        and 0 < int(r.get("height") or 0) <= (max_height or 4320)]
    if not video_rows:
        return None
    video = max(video_rows, key=lambda r: (r.get("height") or 0, r.get("fps") or 0, r.get("tbr") or 0))
    contains_audio = video.get("acodec") not in {None, "none"}
    audio_rows = [r for r in formats if r.get("vcodec") == "none"
        and str(r.get("acodec", "")).startswith(("mp4a", "aac"))]
    if not contains_audio and not audio_rows:
        return None
    chosen = {"video": video}
    if not contains_audio:
        chosen["audio"] = max(audio_rows, key=lambda r:
            (not str(r.get("format_id", "")).endswith("-drc"), r.get("abr") or r.get("tbr") or 0))
    result = {}
    for name, row in chosen.items():
        headers = {**info.get("http_headers", {}), **row.get("http_headers", {})}
        # HTTP connection/range framing belongs to the relay, not metadata.
        headers = {str(k): str(v) for k, v in headers.items()
            if str(k).lower() not in {"host", "range", "content-length", "connection", "transfer-encoding"}}
        result[name] = HttpMediaSource(name, row["url"], row["filesize"],
            str(row.get("format_id", name)), headers, int(row.get("width") or 0),
            int(row.get("height") or 0), float(row.get("fps") or 0),
            float(row.get("tbr") or 0), contains_audio if name == "video" else True)
    return result


class _Control:
    def __init__(self, cancel_check, storage_guard, limit, timeout=3600):
        self.cancel_check = cancel_check or (lambda: False)
        self.storage_guard = storage_guard or (lambda: None)
        self.max_bytes = int(limit); self.deadline = time.monotonic() + timeout
        self.stop = threading.Event(); self.lock = threading.RLock()
        self.guard_lock = threading.RLock(); self.last_guard = None
        self.transferred = 0; self.requests = 0; self.retries = 0
        self.fatal: Exception | None = None
        self.cancel_lock = threading.Lock()
        self.last_cancel = None

    def check(self, *, streaming=False):
        if self.stop.is_set():
            raise PipelineCancelled("任务已取消")
        # Only coalesce external checks inside the 64 KiB read loop.
        with self.cancel_lock:
            stamp = time.monotonic()
            if not streaming or self.last_cancel is None or stamp - self.last_cancel >= .1:
                if self.cancel_check():
                    raise PipelineCancelled("任务已取消")
                self.last_cancel = stamp
        if self.stop.is_set():
            raise PipelineCancelled("任务已取消")
        if time.monotonic() >= self.deadline:
            raise RangeMediaError("range_timeout")
        with self.lock:
            if self.fatal is not None:
                raise self.fatal
        # The workbench guard scans usage and persists job metadata. Coalesce
        # byte-reader checks across threads instead of writing per 64 KiB.
        with self.guard_lock:
            now = time.monotonic()
            if self.last_guard is None or now - self.last_guard >= .5:
                self.storage_guard(); self.last_guard = now
    def add_bytes(self, count):
        with self.lock:
            if self.transferred + count > self.max_bytes:
                raise RangeMediaError("range_transfer_limit")
            self.transferred += count
    def fail(self, error):
        with self.lock:
            if self.fatal is None: self.fatal = error


class _NullCookieJar(CookieJar):
    """Stateless cookie jar: prevents Set-Cookie persistence across concurrent threads."""
    def set_cookie(self, cookie):
        return None
    def extract_cookies(self, response, request):
        return None
    def add_cookie_header(self, request):
        return None
    def __iter__(self):
        return iter(())
    def __len__(self):
        return 0


class ClosedRangeCache:
    """A bounded RAM LRU plus bounded in-flight queue; no source disk copy."""
    def __init__(self, source: HttpMediaSource, control: _Control, *, proxy="",
                 workers=3, max_blocks=6, prefetch=3):
        self.source = source; self.control = control; self.proxy = proxy or None
        bounded_workers = max(1, min(8, int(workers)))
        self.max_blocks = max(1, min(16, int(max_blocks)))
        self.prefetch = max(0, min(6, int(prefetch)))
        self.max_pending = bounded_workers + self.prefetch + 1
        self.cache = OrderedDict(); self.pending = {}; self.lock = threading.RLock()
        self.pool = futures.ThreadPoolExecutor(max_workers=bounded_workers)
        limits = httpx.Limits(
            max_connections=bounded_workers + 4,
            max_keepalive_connections=bounded_workers + 4,
            keepalive_expiry=30.0,
        )
        client_kwargs = dict(
            trust_env=False,
            follow_redirects=False,
            cookies=_NullCookieJar(),
            limits=limits,
            timeout=httpx.Timeout(8.0, connect=8.0),
        )
        try:
            self._client = httpx.Client(proxy=self.proxy, **client_kwargs)
        except TypeError:
            self._client = httpx.Client(proxies=self.proxy, **client_kwargs)
    def _download(self, index):
        a = index * BLOCK_BYTES; b = min(a + BLOCK_BYTES, self.source.filesize) - 1
        if a < 0 or a > b: raise RangeMediaError("range_offset_invalid")
        block_deadline = time.monotonic() + 25
        last_error = None
        url = self.source.url
        headers = {k:v for k,v in self.source.headers.items() if k.lower() != 'proxy-authorization'}
        headers['Range'] = f'bytes={a}-{b}'
        redirects = 0
        for attempt in range(3):
            self.control.check()
            if time.monotonic() >= block_deadline: break
            try:
                with _private_http_logging():
                    client = self._client
                    while True:
                        self.control.check()
                        if time.monotonic() >= block_deadline:
                            raise RangeMediaError('range_block_timeout')
                        client.cookies.clear()
                        with self.control.lock: self.control.requests += 1
                        with client.stream('GET', url, headers=headers) as response:
                            if response.status_code in {301,302,303,307,308}:
                                location = response.headers.get('location')
                                if not location:
                                    raise RangeMediaError('range_redirect_invalid')
                                try: target = urljoin(url, location)
                                except ValueError:
                                    raise RangeMediaError('range_redirect_invalid') from None
                                if not _allowed_redirect(target):
                                    raise RangeMediaError('range_redirect_invalid')
                                if redirects >= MAX_CDN_REDIRECTS:
                                    raise RangeMediaError('range_redirect_limit')
                                redirects += 1
                                url = target
                                # Only public presentation headers and our
                                # closed Range survive any redirect. Neither
                                # explicit credentials nor Set-Cookie crosses.
                                headers = {k:v for k,v in headers.items() if k.lower() in
                                    {'user-agent','accept','accept-language','accept-encoding','range'}}
                                continue
                            if response.status_code != 206:
                                if response.status_code == 200:
                                    raise RangeMediaError('range_not_supported')
                                raise RangeMediaError('range_http_status')
                            expected = f'bytes {a}-{b}/{self.source.filesize}'
                            if response.headers.get('content-range') != expected:
                                raise RangeMediaError("range_response_invalid")
                            length = response.headers.get('content-length')
                            if length is not None and length != str(b-a+1):
                                raise RangeMediaError('range_response_invalid')
                            data = bytearray()
                            for chunk in response.iter_bytes(chunk_size=65536):
                                self.control.check(streaming=True)
                                if time.monotonic() >= block_deadline:
                                    raise RangeMediaError('range_block_timeout')
                                self.control.add_bytes(len(chunk)); data.extend(chunk)
                                if len(data) > b-a+1:
                                    raise RangeMediaError('range_response_invalid')
                            if len(data) != b-a+1:
                                raise RangeMediaError('range_response_invalid')
                            self.control.check()
                            return bytes(data)
            except httpx.InvalidURL:
                raise RangeMediaError('range_redirect_invalid') from None
            except (httpx.HTTPError, OSError) as error:
                # HTTPX validates Location even with follow_redirects=False;
                # its malformed-URL protocol wrapper must not become a retry.
                if any(isinstance(value, httpx.InvalidURL) for value in
                        (error.__cause__, error.__context__)):
                    raise RangeMediaError('range_redirect_invalid') from None
                last_error = RangeMediaError("range_network_failed")
            except RangeMediaError as error:
                last_error = error
                # Invalid Range responses and exhausted budgets are deterministic.
                if error.error_code not in {"range_block_timeout"}: raise
            if attempt < 2:
                with self.control.lock: self.control.retries += 1
                time.sleep(.1 * (attempt+1))
        raise last_error or RangeMediaError("range_block_timeout")
    def _submit(self, index, *, optional=False):
        with self.lock:
            if index in self.cache: return None
            if index in self.pending: return self.pending[index]
            if len(self.pending) >= self.max_pending:
                if optional: return None
                raise RangeMediaError("range_queue_limit")
            future = self.pool.submit(self._download, index); self.pending[index] = future
            def finish(done):
                try: value = done.result()
                except futures.CancelledError: return
                except Exception as error:
                    self.control.fail(error)
                else:
                    with self.lock:
                        self.cache[index] = value; self.cache.move_to_end(index)
                        while len(self.cache) > self.max_blocks: self.cache.popitem(last=False)
                finally:
                    with self.lock: self.pending.pop(index, None)
            future.add_done_callback(finish)
            return future
    def get(self, index):
        self.control.check()
        with self.lock:
            if index in self.cache:
                value=self.cache[index]; self.cache.move_to_end(index)
                future=None
            else: value=None; future=self._submit(index)
        if value is None:
            while True:
                self.control.check()
                try: value=future.result(timeout=.2); break
                except futures.TimeoutError: continue
        for next_index in range(index+1, min(index+1+self.prefetch,
                (self.source.filesize+BLOCK_BYTES-1)//BLOCK_BYTES)):
            self._submit(next_index, optional=True)
        return value
    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
        try:
            self._client.close()
        except Exception:
            pass
        with self.lock: self.cache.clear(); self.pending.clear()


class _Relay:
    def __init__(self, sources, control, proxy):
        self.control = control; self.token = secrets.token_urlsafe(24)
        self.caches = {k: ClosedRangeCache(v, control, proxy=proxy) for k,v in sources.items()}
        relay=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                bits=self.path.split('/')
                if len(bits)!=3 or bits[1]!=relay.token or bits[2] not in relay.caches:
                    self.send_error(404); return
                cache=relay.caches[bits[2]]; size=cache.source.filesize
                match=re.fullmatch(r'bytes=(\d+)-(\d*)',self.headers.get('Range','bytes=0-'))
                if not match: self.send_error(416); return
                start=int(match[1]); end=min(int(match[2]) if match[2] else size-1,size-1)
                if start>end: self.send_error(416); return
                try:
                    cache.get(start//BLOCK_BYTES)
                    self.send_response(206); self.send_header('Content-Type','video/mp4')
                    self.send_header('Content-Length',str(end-start+1)); self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
                    self.send_header('Accept-Ranges','bytes'); self.send_header('Connection','close'); self.end_headers()
                    while start<=end:
                        relay.control.check(); block=cache.get(start//BLOCK_BYTES)
                        lower=start%BLOCK_BYTES; count=min(len(block)-lower,end-start+1)
                        self.wfile.write(block[lower:lower+count]); start+=count
                except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError): pass
                except Exception as error: relay.control.fail(error)
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler); self.server.daemon_threads=True
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
    def __enter__(self): self.thread.start(); return self
    def url(self,name): return f'http://127.0.0.1:{self.server.server_port}/{self.token}/{name}'
    def __exit__(self,*args):
        self.control.stop.set(); self.server.shutdown(); self.server.server_close()
        for cache in self.caches.values(): cache.close()
        self.thread.join(timeout=1)


def _stop(process):
    if process.poll() is None: process.terminate()
    try: process.wait(timeout=2)
    except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)


def _private_probe(command, control):
    process=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
        env=_local_relay_child_env(),
        text=True,encoding='utf-8',errors='replace',stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0) if os.name=='nt' else 0)
    deadline=time.monotonic()+20
    try:
        while True:
            control.check()
            if time.monotonic()>deadline: raise RangeMediaError('range_probe_timeout')
            try: out,_=process.communicate(timeout=.2); break
            except subprocess.TimeoutExpired: continue
        # The relay can report the precise failure while communicate returns.
        # Preserve it before classifying the child process's resulting exit.
        control.check()
        if process.returncode: raise RangeMediaError('range_probe_nonzero')
        if len(out.encode('utf-8'))>65536: raise RangeMediaError('range_probe_output_limit')
        try: data=json.loads(out)
        except (ValueError,TypeError): raise RangeMediaError('range_probe_json_invalid') from None
        if not isinstance(data,dict): raise RangeMediaError('range_probe_json_invalid')
        return data
    finally: _stop(process)


def _probe_source_duration(ffprobe_path, url, control):
    data=_private_probe([ffprobe_path,'-v','error','-rw_timeout','15000000',
        '-show_entries','format=duration','-of','json',url],control)
    try:
        value=data['format']['duration']
        if type(value) not in (str,int,float): raise ValueError
        duration=float(value)
        if not math.isfinite(duration) or duration<=0: raise ValueError
        return duration
    except (KeyError,TypeError,ValueError,OverflowError):
        raise RangeMediaError('range_source_duration_invalid') from None


def _source_has_zero_origin(ffprobe_path, url, control):
    """Only zero-origin sources share the user's seconds with absolute PTS."""
    data = _private_probe([ffprobe_path, '-v', 'error', '-rw_timeout', '15000000',
        '-show_entries', 'format=start_time:stream=codec_type,start_time',
        '-of', 'json', url], control)
    try:
        starts = [float(data['format']['start_time'])]
        streams = [s for s in data['streams'] if s.get('codec_type') in {'video', 'audio'}]
        if not streams:
            return False
        starts += [float(s['start_time']) for s in streams]
        return all(math.isfinite(x) and abs(x) <= .001 for x in starts)
    except (ValueError, TypeError, KeyError):
        return False


def _probe_output(ffprobe_path, path, control):
    return _private_probe([ffprobe_path,'-v','error','-show_entries',
        'format=duration:stream=codec_type,start_time,duration,width,height,avg_frame_rate','-of','json',str(path)],control)


def _prepare_range_copy(output, partial, sources, relay, control, start, end,
                        expected, source_end, ffmpeg_path, ffprobe_path,
                        max_output_bytes, on_progress):
    """Persist compressed packets with original PTS, not an exact raw clip."""
    command = [ffmpeg_path, '-hide_banner', '-nostdin', '-loglevel', 'error',
               '-xerror', '-y', '-copyts']
    for name in sources:
        command += ['-rw_timeout', '30000000', '-ss', str(start), '-i', relay.url(name)]
    command += ['-to', str(min(source_end, start + expected + .3)), '-map', '0:v:0',
                '-map', '1:a:0' if 'audio' in sources else '0:a:0', '-c', 'copy',
                '-avoid_negative_ts', 'disabled', '-fs', str(max_output_bytes),
                '-movflags', '+faststart', '-progress', 'pipe:1', '-nostats', str(partial)]
    code, _, _ = _run_clip_ffmpeg(command, control, on_progress, expected,
                                progress_start_seconds=start)
    control.check()
    if code:
        raise RangeMediaError('range_prepare_failed')
    media = _probe_output(ffprobe_path, partial, control)
    streams = media.get('streams', [])
    try:
        video = next(x for x in streams if x.get('codec_type') == 'video')
        audio = next(x for x in streams if x.get('codec_type') == 'audio')
        for stream in (video, audio):
            first = float(stream['start_time']); span = float(stream['duration'])
            if (not all(math.isfinite(x) for x in (first, span)) or span <= 0
                    or first > start + .05 or first + span < start + expected - .05):
                raise ValueError
        rate = video.get('avg_frame_rate', '0/1').split('/')
        fps = float(rate[0])/float(rate[1])
        if (any(getattr(sources['video'], key) and video.get(key) != getattr(sources['video'], key)
                for key in ('width', 'height')) or fps <= 0
                or (sources['video'].fps and abs(fps - sources['video'].fps) > .05)
                or not 0 < partial.stat().st_size <= max_output_bytes):
            raise ValueError
    except (ValueError, TypeError, KeyError, StopIteration, ZeroDivisionError):
        raise RangeMediaError('range_output_invalid') from None
    metrics = {'schema_version': 1, 'kind': 'compressed-range-v1',
        'transfer_bytes': control.transferred, 'http_requests': control.requests,
        'block_retries': control.retries, 'block_bytes': BLOCK_BYTES, 'cache_kind': 'bounded_ram',
        'original_start_seconds': start, 'requested_end_seconds': end,
        'exact_duration_seconds': expected, 'source_duration_seconds': source_end,
        'prepared_bytes': partial.stat().st_size, 'width': video['width'], 'height': video['height'],
        'fps': fps, 'packet_start_seconds': float(video['start_time']),
        'packet_end_seconds': float(video['start_time']) + float(video['duration']),
        'encoder': 'copy', 'video_encode_passes': 0, 'credentials_saved': False,
        'receipt_saved': True}
    from web.job_storage import atomic_json
    control.check()
    # This receipt is required to render safely after restart. A failed receipt
    # write cannot publish a source whose timestamp binding is missing.
    atomic_json(output.with_name(output.name + '.range-media.json'), metrics)
    control.check()
    os.replace(partial, output)
    return RangeMediaResult(output, expected, 'copy', metrics)


def _run_clip_ffmpeg(command, control, on_progress, expected_duration, *, progress_start_seconds=0):
    process=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
        env=_local_relay_child_env(),
        text=True,encoding='utf-8',errors='replace',stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0) if os.name=='nt' else 0)
    messages=queue.Queue(maxsize=128); errors=deque(maxlen=40); media_time=0.0
    latest_media_time=0.0
    def progress():
        nonlocal latest_media_time
        for line in process.stdout:
            if line.startswith('out_time_us='):
                try: latest_media_time=max(latest_media_time,int(line.partition('=')[2])/1000000-progress_start_seconds)
                except ValueError: pass
            try: messages.put(line.strip(),timeout=.2)
            except queue.Full: pass
    def error():
        for line in process.stderr: errors.append(re.sub(r'https?://\S+','[URL]',line.strip()))
    readers=[threading.Thread(target=progress,daemon=True),threading.Thread(target=error,daemon=True)]
    for thread in readers: thread.start()
    last_emit=0
    try:
        while process.poll() is None:
            control.check()
            try: line=messages.get(timeout=.2)
            except queue.Empty: continue
            if line.startswith('out_time_us='):
                try: media_time=max(media_time,int(line.partition('=')[2])/1000000-progress_start_seconds)
                except ValueError: continue
                if on_progress and time.monotonic()-last_emit>=2:
                    last_emit=time.monotonic()
                    try: on_progress(f'片段下载 {min(100,round(media_time*100/expected_duration))}% · 已读取{control.transferred//1024**2}MiB')
                    except Exception: pass  # A monitor error must not abandon the worker.
    finally:
        _stop(process)
        for thread in readers: thread.join(timeout=1)
        process.stdout.close(); process.stderr.close()
    return process.returncode, '\n'.join(errors)[-8192:], max(media_time,latest_media_time)


def try_download_range_clip(info: dict, output_path: str | Path, start_seconds: float,
        end_seconds: float, *, max_height: int | None=1080, proxy: str='',
        ffmpeg_path: str='ffmpeg', ffprobe_path: str='ffprobe', cancel_check=None,
        on_progress=None, storage_guard=None, max_transfer_bytes=20*1024**3,
        max_output_bytes=10*1024**3, prepare_for_burn: bool=False) -> RangeMediaResult | None:
    sources=select_http_mp4_sources(info,max_height)
    if sources is None: return None
    start=float(start_seconds); end=float(end_seconds)
    if not all(math.isfinite(x) for x in (start,end)) or start<0 or end<=start:
        raise RangeMediaError('range_scope_invalid')
    if not 0<int(max_transfer_bytes)<=20*1024**3 or not 0<int(max_output_bytes)<=20*1024**3:
        raise RangeMediaError('range_budget_invalid')
    output=Path(output_path).resolve(); output.parent.mkdir(parents=True,exist_ok=True)
    if output.exists(): raise RangeMediaError('range_output_exists')
    if shutil.disk_usage(output.parent).free<min(int(max_output_bytes),128*1024**2)+128*1024**2:
        raise RangeMediaError('range_disk_low')
    control=_Control(cancel_check,storage_guard,max_transfer_bytes)
    partial=output.with_name(output.stem+f'.range-{uuid.uuid4().hex}.partial.mp4')
    try:
        control.check()
        with _Relay(sources,control,proxy) as relay:
            source_end=max(_probe_source_duration(ffprobe_path,relay.url(name),control) for name in sources)
            if not math.isfinite(source_end) or source_end<=0:
                raise RangeMediaError('range_source_duration_invalid')
            expected=min(end,source_end)-start
            if expected<=0: raise RangeMediaError('range_scope_invalid')
            if prepare_for_burn:
                if not all(_source_has_zero_origin(ffprobe_path, relay.url(name), control) for name in sources):
                    return None  # Keep the established relative-time precise cut.
                return _prepare_range_copy(output, partial, sources, relay, control,
                    start, end, expected, source_end, ffmpeg_path, ffprobe_path,
                    max_output_bytes, on_progress)
            selected=select_encoder(ffmpeg_path,cancel_check=cancel_check)
            choices=[selected]+([EncoderChoice('libx264',False)] if selected.hardware else [])
            used=None
            for encoder in choices:
                command=[ffmpeg_path,'-hide_banner','-nostdin','-loglevel','error','-xerror','-y']
                for name in sources: command+=['-rw_timeout','30000000','-ss',str(start),'-i',relay.url(name)]
                command+=['-t',str(expected),'-map','0:v:0','-map','1:a:0' if 'audio' in sources else '0:a:0','-c:v',encoder.name]
                if encoder.name=='h264_nvenc':
                    cap=max(128,int(max_output_bytes*8/expected/1000)-160)
                    rate=max(128,min(int(sources['video'].tbr or 2300),cap))
                    command+=['-preset','p3','-tune','hq','-rc','vbr','-cq','20','-b:v',f'{rate}k',
                        '-maxrate',f'{min(cap,max(rate,int(rate*1.5)))}k','-bufsize',f'{cap*2}k']
                elif encoder.name=='libx264': command+=['-preset','medium','-crf','20']
                elif encoder.name=='h264_qsv': command+=['-global_quality','20']
                else: command+=['-quality','quality','-qp_i','20','-qp_p','20']
                command+=['-c:a','aac','-b:a','128k','-fs',str(max_output_bytes),
                    '-movflags','+faststart','-progress','pipe:1','-nostats',str(partial)]
                code,error,completed=_run_clip_ffmpeg(command,control,on_progress,expected)
                control.check()
                if code==0: used=encoder.name; break
                if not (encoder.hardware and hardware_startup_failure(error, completed, range_clip=True)):
                    raise RangeMediaError('range_encode_failed')
            if used is None: raise RangeMediaError('range_encode_failed')
            media=_probe_output(ffprobe_path,partial,control)
            duration=float(media.get('format',{}).get('duration',0)); streams=media.get('streams',[])
            if not math.isfinite(duration) or duration<=0 or abs(duration-expected)>.15 or not {'video','audio'}.issubset({x.get('codec_type') for x in streams}):
                raise RangeMediaError('range_output_invalid')
            starts=[float(x.get('start_time',99)) for x in streams]
            video=next(x for x in streams if x.get('codec_type')=='video')
            if any(not math.isfinite(x) or abs(x)>.05 for x in starts) or any(
                    getattr(sources['video'],key) and video.get(key)!=getattr(sources['video'],key)
                    for key in ('width','height')) or partial.stat().st_size>max_output_bytes:
                raise RangeMediaError('range_output_invalid')
            control.check(); os.replace(partial,output)
            metrics={'transfer_bytes':control.transferred,'http_requests':control.requests,
                'block_retries':control.retries,'block_bytes':BLOCK_BYTES,'cache_kind':'bounded_ram',
                'max_cached_blocks_per_stream':6,'max_pending_per_stream':7,
                'original_start_seconds':start,'requested_end_seconds':end,
                'real_duration_seconds':duration,'encoder':used,'credentials_saved':False}
            receipt=output.with_name(output.name+'.range-media.json')
            # A successful media file must not turn into a failed task because
            # a monitor/receipt writer temporarily hits a Windows sharing lock.
            metrics['receipt_saved']=False
            temporary=receipt.with_name(receipt.name+f'.{uuid.uuid4().hex}.tmp')
            for attempt in range(6):
                try:
                    temporary.write_text(json.dumps({**metrics,'receipt_saved':True},ensure_ascii=False,indent=2),encoding='utf-8')
                    os.replace(temporary,receipt); metrics['receipt_saved']=True; break
                except OSError: time.sleep(.05)
            return RangeMediaResult(output,duration,used,metrics)
    except RangeMediaError as error:
        error.partial_path=partial if partial.exists() else None
        raise
    except (httpx.HTTPError,OSError,ValueError,KeyError) as error:
        raise RangeMediaError('range_media_failed') from None
    finally: control.stop.set()
