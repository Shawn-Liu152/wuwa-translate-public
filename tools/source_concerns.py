"""Read-only source-location hints. No model requests or review authority."""
from __future__ import annotations

import hashlib
import html
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.parser.srt_parser import parse_srt, timestamp_to_ms


def _video_id(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme != 'https' or parts.username or parts.password or parts.port
                or parts.fragment):
            return None
        if parts.hostname in {'youtube.com', 'www.youtube.com', 'm.youtube.com'}:
            value = (parse_qs(parts.query).get('v', [''])[0] if parts.path == '/watch'
                     else parts.path.removeprefix('/live/') if parts.path.startswith('/live/') else '')
        elif parts.hostname == 'youtu.be':
            value = parts.path.lstrip('/')
        else:
            return None
        return value if re.fullmatch(r'[A-Za-z0-9_-]{11}', value) else None
    except ValueError:
        return None


def write_source_concerns(source_srt, report_path, *, source_language='en',
                          clip_start_ms=0, source_url='', generation=None,
                          entity_policy='contextual-ordinary-v1', official_terms=None,
                          reuse_existing=False, cue_classes=None):
    if not isinstance(source_language, str) or source_language not in ('en', 'ja', 'ko'):
        raise ValueError('Invalid source language')
    if type(clip_start_ms) is not int or not 0 <= clip_start_ms < 360000000:
        raise ValueError('Invalid clip start')
    if generation is not None and (type(generation) is not int or generation < 0):
        raise ValueError('Invalid generation')
    if not isinstance(source_url, str):
        raise ValueError('Invalid source URL')
    if official_terms is None:
        official_terms = {}
    if not isinstance(official_terms, dict) or not all(isinstance(k,str) and k and isinstance(v,str) and v for k,v in official_terms.items()):
        raise ValueError('Invalid official terms')
    cue_classes = {} if cue_classes is None else cue_classes
    if not isinstance(cue_classes,dict) or not all(type(k) is int and k>0 and isinstance(v,str)
            and v in ('already_zh','english_reaction','music_sfx','mixed','unknown') for k,v in cue_classes.items()):
        raise ValueError('Invalid cue classification')
    # Validate policy even for an empty source.
    resolve_entity_candidates('', {}, source_language=source_language, policy=entity_policy)
    source, target = Path(source_srt), Path(report_path)
    visual = target.with_suffix('.html')
    if (target.resolve() == visual.resolve() or source.resolve() in (target.resolve(), visual.resolve())
            or target.is_symlink() or visual.is_symlink()
            or not reuse_existing and (target.exists() or visual.exists())):
        raise FileExistsError('Source report already exists or aliases input')
    raw = source.read_bytes()
    source_sha = hashlib.sha256(raw).hexdigest()
    rows = parse_srt(source)
    if source.read_bytes() != raw:
        raise ValueError('Source changed while reading')
    seen = set()
    video_id = _video_id(source_url)
    report = {'schema_version': 1, 'source_sha256': source_sha, 'generation': generation,
        'official_terms_sha256': hashlib.sha256(json.dumps(official_terms, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest(),
        'cue_classes_sha256': hashlib.sha256(json.dumps(cue_classes, sort_keys=True).encode('utf-8')).hexdigest(),
        'source_language': source_language, 'entity_policy': entity_policy,
        'decision_origin': 'deterministic_source_preflight', 'audio_verified': False,
        'clip_offset_ms': clip_start_ms, 'items': [], 'ordinary_exclusions': []}
    for index, row in enumerate(rows):
        start, end = timestamp_to_ms(row.start), timestamp_to_ms(row.end)
        if row.id in seen or start < clip_start_ms or end <= start:
            raise ValueError('Invalid source ID or time range')
        seen.add(row.id)
        discoveries = resolve_entity_candidates(row.text, official_terms, source_language=source_language, policy=entity_policy)
        reasons = []
        if cue_classes.get(row.id) == 'unknown':
            reasons.append('source_classification_unverified')
        if any(item.get('classification') == 'possible_entity' for item in discoveries):
            reasons.append('unknown_entity')
        elif any(item.get('requires_review') for item in discoveries):
            reasons.append('entity_source_unverified')
        if index in (0, len(rows)-1) and not re.search(r'[.!?。！？][\s\"\u2019\u201d]*$', row.text):
            reasons.append('boundary_fragment_possible')
        for entry in discoveries:
            if entry.get('classification') == 'ordinary_expression':
                report['ordinary_exclusions'].append({'source_id': row.id,
                    'source_span': entry['source_span'], 'rule': entry['evidence'],
                    'decision_origin': report['decision_origin']})
        if reasons:
            report['items'].append({'concern_id': hashlib.sha256(
                f'{source_sha}:{row.id}:{start}:{end}'.encode('utf-8')).hexdigest(),
                'source_id': row.id, 'source': row.text, 'source_sha256': source_sha,
                'original_start_ms': start, 'original_end_ms': end,
                'clip_start_ms': start-clip_start_ms, 'clip_end_ms': end-clip_start_ms,
                'reason_codes': reasons, 'entity_evidence': discoveries,
                'location_url': f'https://www.youtube.com/watch?v={video_id}&t={start//1000}s' if video_id else None,
                'audio_verified': False, 'needs_source_verification': True})
    encoded = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
    content = '<!doctype html><meta charset="utf-8"><title>原文疑点定位</title><h1>原文疑点定位</h1>'
    content += '<p>规则线索，尚未核验原声；不代表已确认错译或通过审校。</p>'
    for item in report['items']:
        content += f'<article><h2>#{item["source_id"]} · 原片 {item["original_start_ms"]/1000:.3f}s</h2>'
        content += '<p>' + html.escape(item['source']) + '</p><p>' + html.escape(', '.join(item['reason_codes'])) + '</p>'
        if item['location_url']:
            content += '<a rel="noreferrer" href="' + html.escape(item['location_url'], quote=True) + '">核对原片位置</a>'
        content += '</article>'
    # Exclusive creation: reports never replace source, risk, or review files.
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and target.read_text(encoding='utf-8') != encoded:
        raise ValueError('Source report binding changed')
    if visual.exists() and visual.read_text(encoding='utf-8') != content:
        raise ValueError('Source report HTML changed')
    if not target.exists():
        with target.open('x', encoding='utf-8', newline='\n') as output:
            output.write(encoded)
    if not visual.exists():
        with visual.open('x', encoding='utf-8', newline='\n') as output:
            output.write(content)
    return report
