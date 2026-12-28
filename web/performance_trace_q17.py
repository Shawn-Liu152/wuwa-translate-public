"""Small execution spans, independent of review and download authorization."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from html import escape
import math
import json
import os
from pathlib import Path
import tempfile
import time
import uuid

CLOCK_ID = uuid.uuid4().hex
MAX_EVENTS = 1024
STAGES = {
    'source_wait': '源视频等待媒体资源', 'source_download': '源视频准备（含下载/裁切）',
    'download_wait': '字幕素材等待媒体资源', 'download': '字幕素材准备',
    'translation': '字幕流水线（含翻译/复核）', 'burn_wait': '最终成片等待媒体资源',
    'early_wait': '提前编码等待媒体资源', 'input_check': '成片输入校验',
    'segment_check': '中间编码段校验', 'encode': '实际字幕编码',
    'assembly_check': '完整成片校验', 'concat': '完整成片拼接',
    'parts_check': '已有分P校验', 'split': '实际分P',
}


def write_diagnostic(path, payload):
    """Atomic visibility without business-record fsync or contention retries.

    Diagnostics may be lost on sudden power loss; missing records stay unknown.
    The caller validates the private task path before this best-effort write.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix='performance-', suffix='.tmp', dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as out:
            json.dump(payload, out, ensure_ascii=False, allow_nan=False)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def _current(job, generation, token):
    if token is not None:
        # Independent source-media work survives a subtitle generation change.
        return ((job.get('exports') or {}).get('source_video') or {}).get('token') == token
    return job.get('generation', 0) == generation


@contextmanager
def stage_span(manager, job_id, generation, stage, *, token=None, segment_index=None):
    """Best-effort diagnostics; no business activity, exceptions or permissions."""
    if stage not in STAGES:
        raise ValueError('Unknown performance stage')
    started = time.monotonic()
    row = {'id': uuid.uuid4().hex, 'clock_id': CLOCK_ID, 'stage': stage,
           'generation': generation, 'started_at': _utc_now(),
           'mono_start': started, 'state': 'running'}
    if token is not None:
        row['source_token'] = token
    if type(segment_index) is int and segment_index > 0:
        row['segment_index'] = segment_index
    def store(begin=False):
        try:
            with manager.lock:
                job = manager._load(job_id)
                if (job.get('options') or {}).get('dry_run') or (begin and not _current(job, generation, token)):
                    return
                backend = getattr(manager, '_load_performance_trace', None)
                trace = backend(job_id) if backend is not None else job.get('performance_trace')
                if trace is None:
                    trace = {'schema_version': 1, 'events': []}
                if trace.get('schema_version') != 1 or not isinstance(trace.get('events'), list):
                    return
                if begin:
                    if len(trace['events']) >= MAX_EVENTS:
                        trace['truncated'] = True
                    else:
                        trace['events'].append(dict(row))
                else:
                    matches = [x for x in trace['events'] if isinstance(x, dict) and x.get('id') == row['id']]
                    if len(matches) != 1:
                        return
                    target = matches[0]
                    # Close only this exact historical observation. Never
                    # refresh business activity or overwrite a newer attempt.
                    identity = ('generation', 'stage', 'clock_id', 'source_token',
                                'segment_index', 'mono_start', 'started_at')
                    if target.get('state') != 'running' or any(target.get(k) != row.get(k) for k in identity):
                        return
                    target.update(row)
                writer = getattr(manager, '_save_performance_trace', None)
                if writer is not None:
                    writer(job_id, trace)
                else:
                    job['performance_trace'] = trace
                    manager._save(job)
        except Exception:
            # Losing diagnostics cannot erase paid translation/render results.
            pass
    store(begin=True)
    outcome = {}
    state = 'finished'
    try:
        yield outcome
    except BaseException as error:
        state = ('cancelled' if type(error).__name__ == 'PipelineCancelled'
                 or getattr(error, 'error_code', None) == 'burn_cancelled' else 'error')
        raise
    finally:
        ended = time.monotonic()
        if state == 'finished' and outcome.get('state') in {'error', 'cancelled'}:
            state = outcome['state']
        row.update(ended_at=_utc_now(), mono_end=ended, state=state)
        if outcome.get('outcome') in {'reused', 'deferred'}:
            row['outcome'] = outcome['outcome']
        store()


def _union(intervals):
    total, end = 0.0, None
    for left, right in sorted(intervals):
        if end is None or left > end:
            total += right-left
            end = right
        elif right > end:
            total += right-end
            end = right
    return total


def summarize_trace(job):
    from web.job_storage import parse_activity_timestamp
    trace = job.get('performance_trace') or {}
    events = trace.get('events') if isinstance(trace, dict) and trace.get('schema_version') == 1 else None
    preparation = {'download_wait', 'download'}
    source_stages = {'source_wait', 'source_download'}
    rows = {stage: {'label': label,
                   'scope': ('job_source_preparation' if stage in preparation else
                             'current_source_token' if stage in source_stages else 'current_generation'),
                   'active_seconds': None, 'completed_count': 0,
                   'failed_count': 0, 'unfinished_count': 0, 'reused_count': 0}
            for stage, label in STAGES.items()}
    intervals = {stage: {} for stage in STAGES}
    recorded = 0
    for event in events if isinstance(events, list) else []:
        if (not isinstance(event, dict) or not isinstance(event.get('stage'), str) or event.get('stage') not in STAGES
                or type(event.get('generation')) is not int or event['generation'] < 0
                or event['generation'] > job.get('generation', 0)):
            continue
        if event['stage'] in source_stages and event.get('source_token') is not None:
            if not _current(job, event['generation'], event['source_token']):
                continue
        elif event['stage'] not in preparation and event['generation'] != job.get('generation', 0):
            continue
        stage, state = event['stage'], event.get('state')
        row = rows[stage]
        recorded += 1
        if not isinstance(state, str) or state not in {'finished', 'error', 'cancelled'}:
            row['unfinished_count'] += 1
            continue
        left, right, clock = event.get('mono_start'), event.get('mono_end'), event.get('clock_id')
        if (not isinstance(clock, str) or len(clock) != 32 or
                any(type(x) not in (float, int) or not math.isfinite(x) for x in (left, right))
                or left < 0 or right < left):
            row['unfinished_count'] += 1
            continue
        intervals[stage].setdefault(clock, []).append((left, right))
        row['completed_count' if state == 'finished' else 'failed_count'] += 1
        row['reused_count'] += int(state == 'finished' and event.get('outcome') == 'reused')
    for stage, clocks in intervals.items():
        if clocks:
            # Monotonic values from different processes are never compared.
            rows[stage]['active_seconds'] = round(sum(_union(values) for values in clocks.values()), 3)
    known = [(r['active_seconds'], s) for s, r in rows.items() if r['active_seconds'] is not None]
    wait = None
    try:
        timing = job.get('delivery_timing') or {}
        if timing.get('schema_version') == 1:
            left = parse_activity_timestamp(timing.get('subtitles_ready_at'))
            right = parse_activity_timestamp(((job.get('exports') or {}).get('burned_video') or {}).get('queued_at'))
            if left is not None and right is not None and right >= left:
                wait = round((right-left).total_seconds(), 3)
    except (TypeError, ValueError, AttributeError):
        pass
    return {'schema_version': 1, 'scope': 'stage_scopes', 'recorded_count': recorded,
            'truncated': bool(trace.get('truncated')) if isinstance(trace, dict) else False,
            'stages': rows, 'longest_observed_stage': max(known)[1] if known else None,
            'is_critical_path_proof': False, 'is_end_to_end_time': False,
            'first_subtitle_to_current_burn_request_seconds': wait,
            'wait_note': '首份字幕就绪到本次成片请求的间隔，可能包含审校、素材准备、中途修改和人工操作，不是纯审校耗时；缺少记录保持未知。',
            'note': '字幕素材准备为本任务各代次累计；源视频为当前下载token（可跨字幕代次）；翻译与编码为当前字幕代次。同阶段同进程重叠只算一次，跨进程分别累计。各行有重叠，不可相加为交付总时间。未结束/缺少记录保持未知；最长观测步骤不等于关键路径。'}


def render_report(job):
    summary = summarize_trace(job)
    rows = []
    for item in summary['stages'].values():
        seconds = '未记录' if item['active_seconds'] is None else f"{item['active_seconds']:.3f} 秒"
        rows.append('<tr><td>'+escape(item['label'])+'</td><td>'+seconds+'</td><td>'+
            str(item['completed_count'])+'/'+str(item['failed_count'])+'/'+str(item['unfinished_count'])+'</td></tr>')
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>任务耗时诊断</title>'
            '<style>body{font:16px system-ui;max-width:960px;margin:40px auto;padding:16px}table{border-collapse:collapse;width:100%}td,th{padding:8px;border-bottom:1px solid #ddd;text-align:left}</style>'
            '<h1>任务耗时诊断</h1><p>'+escape(summary['note'])+'</p><p>'+escape(summary['wait_note'])+
            ' '+('未记录' if summary['first_subtitle_to_current_burn_request_seconds'] is None else str(summary['first_subtitle_to_current_burn_request_seconds'])+' 秒')+'</p>'
            '<p>这张表不判断翻译质量或五倍提速；完整交付总时间仍以工作台实际下载许可记录为准。</p>'
            +('<p>记录已达到容量上限，诊断不完整。</p>' if summary['truncated'] else '')+
            '<table><tr><th>步骤</th><th>活动时间</th><th>完成/失败或取消/未结束</th></tr>'+''.join(rows)+'</table></html>')
