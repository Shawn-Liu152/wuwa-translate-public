"""Internal early encodes; delivery is authorized against the final review.

The same single GPU executor serves early segments and final assembly. Candidate
files are never registered downloads. Final assembly re-slices the current final
subtitle and reuses only exactly matching, receipt-validated segment inputs.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from pipeline.parser.srt_parser import (Subtitle, parse_srt, save_srt,
    ms_to_timestamp, timestamp_to_ms)
from pipeline.media_segments import (ProcessingSegment, segment_input_fingerprint,
    validate_segment_receipt, write_segment_receipt, plan_processing_segments,
    concat_segments, split_by_size, load_split_receipt, split_file_signature)
from pipeline import subtitle_burner as burner
from web.job_storage import now, atomic_json
from web.storage_preflight import estimate_burn_storage, StorageEstimate
from web.runtime_budget import runtime_budget, DiskBudgetGuard
from web.performance_trace_q17 import stage_span


def delivery_media_extent(video, base_trim, options, ffprobe_path):
    _, _, duration = burner._probe_video(ffprobe_path, video)
    start = float(options.get('clip_start_ms', 0) or 0) / 1000 if options.get('clip_enabled') else 0
    end = start + (base_trim.duration_seconds if base_trim else duration or 0)
    if not math.isfinite(end) or end <= start:
        raise ValueError('Unknown video duration')
    return start, end


def _encode_ordered(items, workers, encode):
    """Bound queued work and observe any failed segment before refilling."""
    outputs = [None] * len(items)
    abort = threading.Event()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='nvenc-seg') as pool:
        active = {}
        position = 0
        try:
            while active or position < len(items):
                while len(active) < workers and position < len(items):
                    future = pool.submit(encode, items[position], abort.is_set)
                    active[future] = position
                    position += 1
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    outputs[active.pop(future)] = future.result()
        except BaseException:
            abort.set()
            for pending in active:
                pending.cancel()
            raise
    return outputs


def _prepare_display(cues):
    return [(timestamp_to_ms(c.start), timestamp_to_ms(c.end), c.text) for c in cues]


def cut_display(source: Path, output: Path, start: float, end: float, *, prepared=None) -> str:
    """Canonicalize display IDs so full/early render contents compare exactly."""
    left, right = round(start * 1000), round(end * 1000)
    rows = []
    if prepared is None:
        prepared = _prepare_display(parse_srt(str(source)))
    for begin, finish, text in prepared:
        a, b = max(left, begin), min(right, finish)
        if a < b and text.strip():
            rows.append(Subtitle(len(rows) + 1, ms_to_timestamp(a-left),
                                 ms_to_timestamp(b-left), text))
    output.parent.mkdir(parents=True, exist_ok=True)
    save_srt(str(output), rows)
    return hashlib.sha256(output.read_bytes()).hexdigest()


def segment_storage_estimate(info, media_duration, segment_duration):
    # Forecast only this interval's encoded output, keeping input-copy reserve
    # when the burner cannot establish a hardlink staging path.
    scaled = math.ceil(info['source_bytes'] * segment_duration / max(media_duration, segment_duration))
    expected = estimate_burn_storage(scaled, duration_seconds=segment_duration,
        width=info.get('width'), height=info.get('height'), source_staged=True)
    reserve = (info['source_bytes'] if not info.get('source_staged')
               and info.get('staging_copy_required', True) else 0)
    return StorageEstimate('segment_burn',expected.media_bytes,expected.additional_bytes+reserve,'segment_burn_estimate')


def _file_sha(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(4*1024**2),b''):
            value.update(block)
    return value.hexdigest()


class SegmentDeliveryMixin:
    def _segment_generation_current(self, job_id, generation):
        try:
            job = self._load_raw_job_unlocked(job_id)
            return (job.get('generation', 0) == generation and
                    job.get('status') not in {'paused', 'failed', 'cancelled'})
        except (OSError, ValueError):
            return False

    def _segment_workers_active(self, job_id):
        return any(key[0]==job_id and not future.done() for key,future in self.segment_futures.items())

    def _segment_directory(self, job_id):
        directory = self._workspace(job_id) / 'segment-delivery'
        directory.mkdir(exist_ok=True)
        self._safe_job_path(job_id, directory)
        self._validate_workspace_tree(job_id)
        return directory

    def _segment_cancelled(self, job_id, generation, fingerprint=None):
        with self.lock:
            if not self._accepting_work:
                return True
            event = self.burn_cancel_events.get(job_id)
            if event is not None and event.is_set():
                return True
            if any(guard.exceeded.is_set() for (ident, gen, _), guard in self._runtime_guards.items()
                   if ident == job_id and gen == generation):
                return True
            try:
                raw = self._load_raw_job_unlocked(job_id)
            except (OSError, ValueError):
                return True
            if (raw.get('generation', 0) != generation
                    or raw.get('status') in {'paused', 'failed', 'cancelled'}):
                return True
            if fingerprint is not None:
                export = (raw.get('exports') or {}).get('burned_video') or {}
                if export.get('input_fingerprint') != fingerprint or export.get('status') not in {'queued', 'running'}:
                    return True
                try:
                    job = self._load(job_id)
                    video, _, _ = self._burn_media_spec(job)
                    subtitle_value = self._burn_subtitle_value(job, job.get('artifacts') or {})
                    subtitle = self._safe_job_path(job_id, subtitle_value)
                    if self._burn_job_fingerprint(job, video, subtitle) != fingerprint:
                        return True
                except (OSError, ValueError, TypeError):
                    return True
            return False

    def _early_segment_ready(self, job_id, generation, payload):
        with self.lock:
            if not self._segment_generation_current(job_id, generation):
                return
            job = self._load(job_id)
            options = job.get('options') or {}
            if not (options.get('segment_pipeline') and options.get('burn_after_translation')) or options.get('dry_run'):
                return
            if not isinstance(payload, dict) or payload.get('candidate_only') is not True:
                return
            index = int(payload['index']) + 1
            start, end = float(payload['start_seconds']), float(payload['end_seconds'])
            if index < 1 or not math.isfinite(start+end) or start < 0 or end <= start:
                raise ValueError('Invalid segment bounds')
            # An admitted worker owns its candidate bytes and progress until
            # it exits. Final delivery independently checks the latest inputs.
            key = (job_id, generation, index)
            prior = self.segment_futures.get(key)
            if prior is not None and not prior.done():
                return
            source = self._safe_job_path(job_id, payload['final_srt_path'])
            if hashlib.sha256(source.read_bytes()).hexdigest() != payload['subtitle_sha256']:
                raise ValueError('Early subtitle binding changed')
            items = job.setdefault('exports', {}).setdefault('processing_segments', {}).setdefault('items', [])
            entry = next((x for x in items if x['index'] == index), None)
            if entry is None:
                entry = {'index': index}
                items.append(entry)
            entry.update(start_seconds=start, end_seconds=end, generation=generation,
                         review_required=bool(payload.get('review_required')), progress=0,
                         status='review' if payload.get('review_required') else 'pending')
            self._save(job)
            if entry['review_required']:
                return
            # Copy normalized candidate while callback files are immutable. The
            # source/review receipt is checked again inside the worker.
            directory = self._segment_directory(job_id)
            subtitle = directory / f'candidate-{generation}-{index:04d}.srt'
            digest = cut_display(source, subtitle, start, end)
            entry['candidate_digest'] = digest
            self._save(job)
            snapshot = dict(payload)
            snapshot['candidate_path'] = str(subtitle)
            self.segment_futures[key] = self.burn_pool.submit(
                self._encode_early_segment, job_id, generation, index, snapshot)

    def _encode_early_segment(self, job_id, generation, index, payload):
        acquired=False
        key=(job_id,generation,f'segment_burn_{index}')
        def stop_for_space():
            self._set_segment_state(job_id,generation,index,'failed',
                message='任务目录空间不足，已保留完成片段',error_code=guard.reason)
        guard=DiskBudgetGuard(self._disk_usage,self._runtime_disk_limit(),stop_for_space,
            free_bytes=self._runtime_disk_free,on_disk_limit=stop_for_space)
        with self.lock:
            self._runtime_guards[key]=guard
        guard.thread.start()
        try:
            with stage_span(self,job_id,generation,'early_wait',segment_index=index):
                while not self._media_io_lock.acquire(timeout=.25):
                    if self._segment_cancelled(job_id,generation):
                        return
                acquired=True
            guard.checkpoint()
            if self._segment_cancelled(job_id, generation):
                return
            with self.lock:
                job = self._load(job_id)
                # Missing/in-flight media is deferred until final delivery.
                video, base_trim, _ = self._burn_media_spec(job)
            for name, sha in [('final_srt_path','subtitle_sha256'), ('risks_path','risks_sha256'),
                              ('round2_results_path','review_sha256')]:
                path = self._safe_job_path(job_id, payload[name])
                if hashlib.sha256(path.read_bytes()).hexdigest() != payload[sha]:
                    return
            subtitle = self._safe_job_path(job_id, payload['candidate_path'])
            start, end = payload['start_seconds'], payload['end_seconds']
            if index == 1 or payload.get('is_last') is True:
                capability = burner.check_burn_capability()
                if not capability.available:
                    raise burner.BurnError(capability.error_code or 'burn_failed')
                media_start, media_end = delivery_media_extent(
                    video, base_trim, job.get('options') or {}, capability.ffprobe_path)
                aligned_start = min(media_start, start) if index == 1 else start
                aligned_end = max(media_end, end) if payload.get('is_last') is True else end
                if (aligned_start, aligned_end) != (start, end):
                    source = self._safe_job_path(job_id, payload['final_srt_path'])
                    aligned = self._safe_job_path(job_id, subtitle.with_suffix('.full-extent.srt'))
                    cut_display(source, aligned, aligned_start, aligned_end)
                    subtitle, start, end = aligned, aligned_start, aligned_end
            self._encode_segment(job_id, generation, job, video, base_trim, index,
                start, end, subtitle)
        except Exception:
            # Optional speculative encoding cannot erase successfully paid
            # translations. Final assembly retries under current review inputs.
            if not guard.exceeded.is_set():
                self._set_segment_state(job_id, generation, index, 'pending', message='等待最终审校或视频准备完成')
        finally:
            if acquired:
                self._media_io_lock.release()
            guard.finish()
            with self.lock:
                if self._runtime_guards.get(key) is guard:
                    self._runtime_guards.pop(key,None)

    def _set_segment_state(self, job_id, generation, index, status, **fields):
        with self.lock:
            if not self._segment_generation_current(job_id, generation):
                return
            job = self._load(job_id)
            items = job.setdefault('exports', {}).setdefault('processing_segments', {}).setdefault('items', [])
            entry = next((x for x in items if x['index'] == index), None)
            if entry is None:
                entry = {'index': index}
                items.append(entry)
            entry.update(status=status, **fields)
            job['updated_at'] = now()
            self._save(job)

    def _encode_segment(self, job_id, generation, job, video, base_trim, index, start, end, subtitle, fingerprint=None, *, faststart=True, cancel_extra=None):
        is_cancelled = lambda: self._segment_cancelled(job_id, generation, fingerprint) or bool(cancel_extra and cancel_extra())
        if is_cancelled():
            raise burner.BurnError('burn_cancelled')
        options = job.get('options') or {}
        offset = float(options.get('clip_start_ms', 0) or 0) / 1000 if options.get('clip_enabled') else 0
        trim_start = (base_trim.start_seconds if base_trim is not None else 0) + start - offset
        if trim_start < -0.001:
            raise ValueError('Segment precedes media')
        capability = burner.check_burn_capability()
        if not capability.available:
            raise burner.BurnError(capability.error_code or 'burn_failed')
        _, _, media_duration = burner._probe_video(capability.ffprobe_path, video)
        if media_duration is None or not math.isfinite(media_duration) or media_duration <= 0:
            raise burner.BurnError('media_duration_unknown')
        media_end = (offset + media_duration if base_trim is None
                     else offset + base_trim.duration_seconds)
        if start >= media_end:
            raise ValueError('字幕片段起点已超出实际媒体，请核对来源与时轴')
        end = min(end, media_end)
        rows = parse_srt(str(subtitle))
        from pipeline.media_timeline import constrain_media_end
        bounded = constrain_media_end(rows, math.floor((end-start)*1000 + 1e-7))
        if any(a.end != b.end for a, b in zip(rows, bounded)):
            # Keep candidate/audit bytes immutable; fingerprint the actual
            # media-bounded derivative so final reuse compares identical input.
            subtitle = subtitle.with_name(subtitle.name + '.media.srt')
            save_srt(str(subtitle), bounded)
        rows = bounded
        segment = ProcessingSegment(index, float(start), float(end), tuple(s.id for s in rows))
        profile = options.get('burn_profile', 'balanced')
        hw = bool(options.get('hardware_decode'))
        content = segment_input_fingerprint(video, subtitle, segment,
            generation='content-cache-v1', profile=profile, hardware_decode=hw)
        # A cached encode has no permission to publish. New attempt/review
        # permission is checked separately; identical exact media+SRT can reuse
        # paid rendering across attempts. Include full media content binding.
        identity=hashlib.sha256((content+self._burn_input_fingerprint(video,subtitle)).encode()).hexdigest()
        directory = self._segment_directory(job_id)
        output, receipt = directory / f'segment-{index:04d}-{identity[:20]}.mp4', directory / f'segment-{index:04d}-{identity[:20]}.json'
        with stage_span(self,job_id,generation,'segment_check',segment_index=index) as span:
            reusable = validate_segment_receipt(receipt, output, identity)
            if reusable: span['outcome'] = 'reused'
        if reusable:
            self._set_segment_state(job_id, generation, index, 'completed', progress=100, reused=True,review_required=False)
            return output
        cancelled = is_cancelled
        if cancelled():
            raise burner.BurnError('burn_cancelled')
        self._set_segment_state(job_id, generation, index, 'running', progress=0,
                                start_seconds=start, end_seconds=end,review_required=False)
        with stage_span(self,job_id,generation,'encode',segment_index=index):
            result = burner.burn_subtitles(burner.BurnRequest(video, subtitle, output,
                burner.MediaTrim(max(0, trim_start), end-start), profile=profile,
                hardware_decode=hw, concat_safe=True, faststart=faststart), cancel_check=cancelled,
                on_progress=lambda value: self._set_segment_state(job_id, generation, index, 'running', progress=value),
                storage_check=lambda info: self._storage_preflight(job_id, generation,
                    segment_storage_estimate(info,media_duration or end-start,end-start)),
                retain_partial_check=lambda: self._budget_exceeded(job_id, generation, 'burn'))
        if cancelled():
            raise burner.BurnError('burn_cancelled')
        write_segment_receipt(receipt, output, identity, segment, encoder=result.encoder)
        self._set_segment_state(job_id, generation, index, 'completed', progress=100, reused=False,review_required=False)
        return output

    def _video_parts_current(self, job):
        parts = (job.get('exports') or {}).get('video_parts') or {}
        export = (job.get('exports') or {}).get('burned_video') or {}
        if parts.get('status') != 'completed' or parts.get('input_fingerprint') != export.get('input_fingerprint'):
            return False
        expected_limit = round(float((job.get('options') or {}).get('max_part_gb', 16)) * 1_000_000_000)
        if parts.get('max_bytes') != expected_limit or not parts.get('parts'):
            return False
        try:
            for item in parts['parts']:
                path = self._safe_job_path(job['id'], (job.get('artifacts') or {}).get(item['artifact'], ''))
                stat = path.stat()
                if not path.is_file() or path.is_symlink() or not 0 < stat.st_size < expected_limit:
                    return False
                if [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns] != item.get('file_signature'):
                    return False
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    @runtime_budget('burn')
    def _run_segmented_video(self, job_id, fingerprint, video, subtitle):
        with self.lock:
            job = self._load(job_id)
            generation = job.get('generation', 0)
            export = (job.get('exports') or {}).get('burned_video') or {}
            if export.get('input_fingerprint') != fingerprint or export.get('status') != 'queued':
                return
            export.update(status='running', started_at=now(), updated_at=now())
            job.setdefault('exports', {})['video_parts'] = {'status':'running', 'current':False, 'parts':[]}
            self._save(job)
        cancelled = lambda: self._segment_cancelled(job_id, generation, fingerprint)
        try:
            with self.lock:
                video, base_trim, _ = self._burn_media_spec(job)
                options = job['options']
                # Part size changes packaging, not rendered frames/audio.
                # Canonical 16 GB keeps existing default assembly receipts
                # compatible; publication still uses the real request binding.
                assembly_job = {**job, 'options': {**options, 'max_part_gb': 16}}
                assembly_fingerprint = self._burn_job_fingerprint(assembly_job, video, subtitle)
                legacy_float_job = {**job, 'options': {**options, 'max_part_gb': 16.0}}
                legacy_float_fingerprint = self._burn_job_fingerprint(legacy_float_job, video, subtitle)
                source = self._safe_job_path(job_id, (job.get('artifacts') or {}).get('final.reviewed.zh.srt') or job['artifacts']['final.zh.srt'])
                capabilities = burner.check_burn_capability()
                if not capabilities.available:
                    raise burner.BurnError(capabilities.error_code or 'burn_failed')
            start, end = delivery_media_extent(video, base_trim, options, capabilities.ffprobe_path)
            original_cues = cues = parse_srt(str(source))
            from pipeline.media_timeline import constrain_media_end
            # Validate the whole timeline before cut_display can omit any
            # wholly out-of-media display cue.
            cues = constrain_media_end(cues, math.floor(end*1000 + 1e-7))
            early = ((job.get('exports') or {}).get('processing_segments') or {}).get('items', [])
            early = sorted((x for x in early if x.get('generation') == generation), key=lambda x:x['index'])
            segments = plan_processing_segments(cues, start, end, options.get('segment_seconds',900))
            if early and abs(early[0]['start_seconds']-start) < .001 and all(abs(a['end_seconds']-b['start_seconds'])<.001 for a,b in zip(early,early[1:])):
                # Keep translated source boundaries rather than re-plan with
                # redistributed display cues, extending only the last tail.
                bounds = [start] + [x['end_seconds'] for x in early if x['end_seconds'] < end-.001] + [end]
                segments = [ProcessingSegment(i+1,a,b,()) for i,(a,b) in enumerate(zip(bounds,bounds[1:]))]
            directory = self._segment_directory(job_id)
            # New version paths allow retry without overwriting prior delivery.
            assembly_record=directory / f'assembly-{assembly_fingerprint[:20]}.json'
            cached={}
            reusable=False
            matched_record=None
            with stage_span(self,job_id,generation,'assembly_check') as span:
                for binding in dict.fromkeys((assembly_fingerprint,legacy_float_fingerprint,fingerprint)):
                    record=directory / f'assembly-{binding[:20]}.json'
                    try:
                        if record.is_symlink() or record.stat().st_size>65536:
                            continue
                        value=json.loads(record.read_text(encoding='utf-8'))
                        if (not isinstance(value,dict) or value.get('input_fingerprint')!=binding
                                or value.get('completed') is not True):
                            continue
                        prior=self._safe_job_path(job_id,value['output'])
                        if prior.is_file() and _file_sha(prior)==value.get('output_sha256'):
                            cached,output,reusable,matched_record=value,prior,True,record
                            break
                    except (OSError,ValueError,TypeError,KeyError):
                        continue
                if reusable: span['outcome'] = 'reused'
            # A verified complete render does not depend on intermediate
            # segment files. Only inspect/rebuild those when assembly misses.
            if not reusable:
                # Single-segment passthrough needs faststart on the segment itself;
                # multi-segment concat always remuxes with +faststart once at assembly.
                seg_faststart = len(segments) == 1
                prepared = []
                display_rows = _prepare_display(original_cues)
                for segment in segments:
                    if cancelled():
                        raise burner.BurnError('burn_cancelled')
                    target = directory / f'final-{generation}-{segment.index:04d}.srt'
                    cut_display(source, target, segment.start_seconds, segment.end_seconds, prepared=display_rows)
                    prepared.append((segment, target))
                workers = 1
                if (len(prepared) >= 2 and capabilities.ffmpeg_path
                        and Path(capabilities.ffmpeg_path).is_file()):
                    try:
                        if burner.select_encoder(capabilities.ffmpeg_path, cancel_check=cancelled).name == 'h264_nvenc':
                            # Single-chip consumer NVENC saturates around 1-2 active streams;
                            # 2 workers overlap probe/staging gaps without 3-way silicon contention.
                            workers = min(2, len(prepared))
                    except burner.BurnError:
                        raise
                    except Exception:
                        workers = 1
                if workers > 1:
                    def encode(item, aborted):
                        segment, target = item
                        return self._encode_segment(
                            job_id, generation, job, video, base_trim,
                            segment.index, segment.start_seconds, segment.end_seconds, target,
                            fingerprint, faststart=seg_faststart, cancel_extra=aborted)
                    outputs = _encode_ordered(prepared, workers, encode)
                else:
                    outputs = [
                        self._encode_segment(job_id, generation, job, video, base_trim,
                            segment.index, segment.start_seconds, segment.end_seconds, target,
                            fingerprint, faststart=seg_faststart)
                        for segment, target in prepared
                    ]
            # Keep invalid/cross-version receipt bytes before replacing this
            # internal cache pointer. Neither pointer grants download access.
            if (not reusable or matched_record!=assembly_record) and assembly_record.is_file():
                saved=assembly_record.with_name(assembly_record.name+'.previous-'+uuid.uuid4().hex[:8])
                if saved.exists():
                    raise FileExistsError('Assembly receipt archive already exists')
                assembly_record.rename(saved)
            if not reusable:
                self._storage_preflight(job_id,generation,StorageEstimate('assembly',None,sum(x.stat().st_size for x in outputs)*2,'segment_sizes'))
                output=directory / f'final-{assembly_fingerprint[:20]}-{uuid.uuid4().hex[:8]}.mp4'
                with stage_span(self,job_id,generation,'concat'):
                    concat_segments(outputs,output,ffmpeg_path=capabilities.ffmpeg_path,
                                    ffprobe_path=capabilities.ffprobe_path,cancel_check=cancelled)
                atomic_json(assembly_record,{'completed':True,'input_fingerprint':assembly_fingerprint,
                    'output':self._relative_job_path(job_id,output),'output_sha256':_file_sha(output)})
            elif matched_record!=assembly_record:
                # A verified legacy default/current-request receipt can seed
                # the packaging-independent pointer without copying the video.
                atomic_json(assembly_record,{**cached,'input_fingerprint':assembly_fingerprint,
                    'derived_from_receipt':self._relative_job_path(job_id,matched_record)})
            limit = round(float(options.get('max_part_gb',16))*1_000_000_000)
            destination = directory / f'parts-{fingerprint[:20]}-{limit}'
            # A complete split can outlive a failed final job save. Include
            # owned retry directories when an earlier, invalid cache was kept.
            candidates = [destination, *sorted(directory.glob(destination.name+'-????????'))]
            parts = None
            with stage_span(self,job_id,generation,'parts_check') as span:
                for prior in candidates:
                    found = load_split_receipt(output, prior, limit, cancel_check=cancelled)
                    if found is not None:
                        destination, parts = prior, found
                        break
                if parts is not None: span['outcome'] = 'reused'
            if parts is None:
                if destination.exists():
                    destination=destination.with_name(destination.name+'-'+uuid.uuid4().hex[:8])
                with stage_span(self,job_id,generation,'split'):
                    parts = split_by_size(output,destination,max_bytes=limit,
                        ffmpeg_path=capabilities.ffmpeg_path,ffprobe_path=capabilities.ffprobe_path,cancel_check=cancelled)
            with self.lock:
                current = self._load(job_id)
                if cancelled() or self._burn_job_fingerprint(current, video, subtitle) != fingerprint:
                    if current.get('generation',0)==generation and (current.get('exports') or {}).get('burned_video',{}).get('input_fingerprint')==fingerprint:
                        current['exports']['burned_video'].update(status='stale',message='字幕或视频已变化，请重新生成',updated_at=now())
                        current['exports']['video_parts']={'status':'pending','current':False,'parts':[]}
                        self._save(current)
                    return
                required = [x for x in self.risks(job_id) if x.get('review_required')]
                if any(x.get('state') not in {'resolved','verified','auto_resolved'} for x in required):
                    raise ValueError('Review changed during assembly')
                if (isinstance(parts, dict) and parts.get('source_file_signature') is not None
                        and split_file_signature(output) != parts['source_file_signature']):
                    raise ValueError('Assembly changed before registration')
                records=[]
                # split_by_size returns receipt dictionary, consume only its
                # verified relative output entries, never user supplied paths.
                part_rows = parts['parts'] if isinstance(parts,dict) else parts
                for i,item in enumerate(part_rows):
                    value = (item.get('path') or item.get('output_path') or item.get('filename') or item.get('file')) if isinstance(item,dict) else item
                    path = Path(value)
                    if not path.is_absolute():
                        path = destination / path
                    path=self._safe_job_path(job_id,path)
                    stat=path.stat()
                    if not 0 < stat.st_size < limit:
                        raise ValueError('Part exceeds upload limit')
                    if (isinstance(item, dict) and item.get('file_signature') is not None
                            and split_file_signature(path) != item['file_signature']):
                        raise ValueError('Part changed before registration')
                    artifact=f'final.part{i+1:02d}.mp4'
                    current.setdefault('artifacts',{})[artifact]=str(path)
                    records.append({'artifact':artifact,'filename':path.name,'size_bytes':stat.st_size,
                        'status':'completed','current':True,'file_signature':[stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns]})
                current['artifacts']['final.zh.burned.mp4']=str(output)
                current['exports']['video_parts']={'status':'completed','current':True,'parts':records,
                    'max_bytes':limit,'input_fingerprint':fingerprint,'completed_at':now()}
                current['exports']['burned_video'].update(status='completed',progress=100,
                    completed_at=now(),updated_at=now(),error_code=None,message=None)
                current['updated_at']=now()
                self._save(current)
        except Exception as error:
            with self.lock:
                if not self._segment_generation_current(job_id,generation):
                    return
                current=self._load(job_id)
                export=(current.get('exports') or {}).get('burned_video') or {}
                if export.get('input_fingerprint') != fingerprint:
                    return
                export.update(status='cancelled' if cancelled() else 'failed',
                    error_code=getattr(error,'error_code','burn_failed'),
                    message='分段成片未完成；已完成片段保留，可重试',updated_at=now())
                current['exports']['video_parts']={'status':'pending','current':False,'parts':[]}
                self._save(current)
