"""Single numeric video range, canonical source coordinates and zero-based exports."""
from __future__ import annotations
import hashlib
import json
import math
import os
import re
from pathlib import Path
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt, timestamp_to_ms, ms_to_timestamp

_TIME = re.compile(r"^(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?$")

def parse_time(value: str | None, *, end=False) -> int | None:
    text = str(value or '').strip()
    if not text:
        return None if end else 0
    match = _TIME.fullmatch(text)
    if not match:
        raise ValueError('起止时间请填写 HH:MM:SS 或 MM:SS，可附最多三位毫秒')
    hours, minutes, seconds, fraction = match.groups()
    if int(seconds) >= 60 or (hours is not None and int(minutes) >= 60):
        raise ValueError('起止时间的分钟和秒须在 00–59 内')
    return ((int(hours or 0)*60 + int(minutes))*60 + int(seconds))*1000 + int((fraction or '').ljust(3,'0') or 0)

def normalize_range(options: dict) -> dict:
    if 'clip_start' in options or 'clip_end' in options:
        start = parse_time(options.get('clip_start'))
        end = parse_time(options.get('clip_end'),end=True)
        enabled = bool(str(options.get('clip_start') or '').strip() or str(options.get('clip_end') or '').strip())
    else:
        start = options.get('clip_start_ms',0)
        end = options.get('clip_end_ms')
        enabled = bool(options.get('clip_enabled',False))
    if isinstance(start,bool) or not isinstance(start,int) or start<0 or start>=360_000_000:
        raise ValueError('开始时间须为非负且小于100小时')
    if end is not None and (isinstance(end,bool) or not isinstance(end,int) or end<=start or end>=360_000_000):
        raise ValueError('结束时间须大于开始时间且小于100小时')
    return {'clip_enabled':enabled,'clip_start_ms':start,'clip_end_ms':end}

def resolve_range(options: dict, duration_seconds: float | None) -> dict:
    result=normalize_range(options)
    if not result['clip_enabled']:
        return result
    if isinstance(duration_seconds,bool) or not isinstance(duration_seconds,(int,float)) or not math.isfinite(duration_seconds) or duration_seconds<=0:
        raise ValueError('无法确认视频时长，暂不能验证剪切范围，请稍后重试')
    duration=round(duration_seconds*1000)
    if result['clip_start_ms']>=duration or (result['clip_end_ms'] is not None and result['clip_end_ms']>duration):
        raise ValueError('剪切范围超出视频实际时长')
    return {**result,'clip_end_ms':result['clip_end_ms'] if result['clip_end_ms'] is not None else duration,
            'source_duration_ms':duration}

def _load_word_binding_events(word_bindings: Path | str | dict | None) -> list[dict]:
    if not word_bindings:
        return []
    if isinstance(word_bindings, dict):
        return list(word_bindings.get('semantic_units') or []) + list(word_bindings.get('events') or [])
    path = Path(word_bindings)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return []
    return _load_word_binding_events(payload) if isinstance(payload, dict) else []


def _audit_boundary_cue(cue: Subtitle, cue_start: int, cue_end: int,
                        start: int, end: int | None, events: list[dict]) -> dict | None:
    """Detect boundary-straddling cues against exact JSON3 word timings without deleting text.

    JSON3 word end_ms values are often the next segment's onset rather than verified
    acoustic endpoints. Preserving canonical text and emitting a review-required audit
    record prevents half-sentence truncation (e.g., dropping 'Who are' while keeping 'you?').
    """
    if not events:
        return None
    straddles_start = cue_start < start < cue_end
    straddles_end = end is not None and cue_start < end < cue_end
    if not (straddles_start or straddles_end):
        return None
    matched = None
    cue_norm = " ".join(cue.text.split())
    for event in events:
        if (event.get('start_ms') == cue_start
                and event.get('end_ms') == cue_end
                and " ".join(str(event.get('text', '')).split()) == cue_norm):
            matched = event
            break
    if not matched or not matched.get('words'):
        return None
    before_start, straddling_start, straddling_end, after_end = [], [], [], []
    for word in matched['words']:
        w_start = int(word['start_ms'])
        w_end = int(word['end_ms'])
        entry = {'text': word['text'], 'start_ms': w_start, 'end_ms': w_end}
        if w_end <= start:
            before_start.append(entry)
        elif w_start < start < w_end:
            straddling_start.append(entry)
        if end is not None:
            if w_start >= end:
                after_end.append(entry)
            elif w_start < end < w_end:
                straddling_end.append(entry)
    if not (before_start or straddling_start or straddling_end or after_end):
        return None
    return {
        'status': 'review_required',
        'source_cue_id': cue.id,
        'event_index': matched.get('event_index'),
        'cue_start_ms': cue_start,
        'cue_end_ms': cue_end,
        'range_start_ms': start,
        'range_end_ms': end,
        'preserved_text': cue.text,
        'before_start_words': before_start,
        'straddling_start_words': straddling_start,
        'straddling_end_words': straddling_end,
        'after_end_words': after_end,
    }


def crop_cues(cues: list[Subtitle], start: int, end: int | None, *, zero_based=False,
              word_bindings: Path | str | dict | None = None,
              audit_out: list[dict] | None = None) -> list[Subtitle]:
    events = _load_word_binding_events(word_bindings)
    out=[]
    for cue in cues:
        cue_start=timestamp_to_ms(cue.start);cue_end=timestamp_to_ms(cue.end)
        left=max(start,cue_start);right=cue_end
        if end is not None: right=min(end,right)
        if right<=left: continue
        audit = _audit_boundary_cue(cue, cue_start, cue_end, start, end, events)
        if audit is not None and audit_out is not None:
            audit_out.append(audit)
        shift=start if zero_based else 0
        out.append(Subtitle(len(out)+1,ms_to_timestamp(left-shift),ms_to_timestamp(right-shift),cue.text))
    return out

def boundary_audit_path(source: Path) -> Path:
    return source.with_name(source.name + '.boundary-audit.json')


def write_range_srt(source: Path | str, target: Path | str, options: dict, *, zero_based=False,
                    require_cues=True, word_bindings_path: Path | str | None = None) -> Path:
    scope=normalize_range(options)
    boundary_audit: list[dict] = []
    cues=crop_cues(parse_srt(str(source)),scope['clip_start_ms'],scope['clip_end_ms'],
                   zero_based=zero_based,word_bindings=word_bindings_path,audit_out=boundary_audit)
    if require_cues and not cues:
        raise ValueError('选定范围没有可用字幕，请调整起止时间')
    target=Path(target);temp=target.with_name(target.name+f'.{os.getpid()}.tmp')
    save_srt(str(temp),cues);os.replace(temp,target)
    receipt = boundary_audit_path(target)
    if boundary_audit:
        receipt_tmp = receipt.with_name(receipt.name + f'.{os.getpid()}.tmp')
        try:
            receipt_tmp.write_text(json.dumps({
                'schema_version': 2,
                'status': 'review_required',
                'selected_source_sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
                'range': scope,
                'zero_based': zero_based,
                'boundary_cues': boundary_audit,
            }, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(receipt_tmp, receipt)
        finally:
            receipt_tmp.unlink(missing_ok=True)
    else:
        receipt.unlink(missing_ok=True)
    return target

def shift_srt_to_original(path: Path | str, start_ms: int) -> None:
    cues=parse_srt(str(path))
    for cue in cues:
        cue.start=ms_to_timestamp(timestamp_to_ms(cue.start)+start_ms)
        cue.end=ms_to_timestamp(timestamp_to_ms(cue.end)+start_ms)
    temp=Path(path).with_suffix('.offset.tmp');save_srt(str(temp),cues);os.replace(temp,path)

def section_args(options: dict) -> list[str]:
    scope=normalize_range(options)
    if not scope['clip_enabled']: return []
    start=f"{scope['clip_start_ms']/1000:.3f}"
    end=f"{scope['clip_end_ms']/1000:.3f}" if scope['clip_end_ms'] is not None else 'inf'
    return ['--download-sections',f'*{start}-{end}','--force-keyframes-at-cuts']
