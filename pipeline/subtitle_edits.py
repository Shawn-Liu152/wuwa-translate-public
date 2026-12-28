"""Job-local AI translation overrides; never risks, TM, or human approval."""
from __future__ import annotations

import hashlib
import json
import os
import uuid
import re
import unicodedata
from pathlib import Path


class EditConflict(ValueError):
    pass


def digest(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_state(path: Path, binding: dict) -> dict:
    if not path.exists():
        return {'schema_version': 1, **binding, 'edit_version': 0,
                'overrides': {}, 'history': []}
    state = json.loads(path.read_text(encoding='utf-8'))
    if state.get('schema_version') != 1:
        raise EditConflict('字幕修正记录版本不兼容')
    if any(state.get(k) != v for k, v in binding.items()):
        raise EditConflict('原文或自动译文已变化，请重新读取字幕')
    return state


def apply_risks(rows, risks):
    by_id = {row.id: row for row in rows}
    for item in risks:
        row = by_id.get(int(item.get('subtitle_id') or 0))
        if row is None:
            continue
        if item.get('state') == 'resolved':
            selected = str(item.get('manual_text', '')).strip() or str(item.get('round2_text', '')).strip()
            if selected:
                row.text = selected
        elif item.get('state') == 'verified' and str(item.get('translated', '')).strip():
            row.text = str(item['translated']).strip()
    return rows


def apply_overrides(rows, state):
    for row in rows:
        edit = state.get('overrides', {}).get(str(row.id))
        if edit:
            row.text = edit['text']
    return rows


def validate_batch(payload, view, state, timestamp):
    if not isinstance(payload, dict) or payload.get('authorization') != 'ai_batch_edit':
        raise ValueError('需要明确授权AI批量修正')
    for key in ('generation', 'canonical_source_sha256', 'automatic_translation_sha256', 'edit_version'):
        if type(payload.get(key)) is not type(view[key]) or payload.get(key) != view[key]:
            raise EditConflict('字幕版本已变化，请重新读取后提交')
    items = payload.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 1000:
        raise ValueError('批量修正必须包含1至1000条')
    current = {r['source_id']: r for r in view['items']}
    seen, changes = set(), []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('修正条目格式错误')
        sid = item.get('source_id')
        if type(sid) is not int or sid in seen:
            raise ValueError('源字幕ID无效或重复')
        seen.add(sid)
        row = current.get(sid)
        if row is None:
            raise EditConflict('源字幕ID已变化')
        if item.get('source_sha256') != row['source_sha256'] or item.get('expected_text') != row['effective_text']:
            raise EditConflict('原文或当前译文已变化')
        text, reason = item.get('text'), item.get('reason')
        if (not isinstance(text, str) or not text.strip() or len(text) > 10000
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 2000):
            raise ValueError('每条修正需要有效译文和理由')
        if (any(unicodedata.category(c) in {'Cc', 'Cf', 'Zl', 'Zp'} for c in text if c != '\n')
                or any(not line.strip() for line in text.split('\n'))
                or re.search(r'\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->', text)):
            raise ValueError('译文不能包含空白段、控制字符或SRT时间结构')
        if any(k in item for k in ('state', 'human_gold', 'remember_for_future', 'actor', 'origin')):
            raise ValueError('AI修正不能修改审批或来源字段')
        if text.strip() != row['effective_text']:
            changes.append({'source_id': sid, 'source_sha256': row['source_sha256'],
                'before': row['effective_text'], 'after': text.strip(), 'reason': reason.strip(),
                'actor': 'Codex AI', 'origin': 'AI', 'human_gold': False,
                'updated_at': timestamp})
    candidate = json.loads(json.dumps(state))
    if changes:
        candidate['edit_version'] += 1
        batch_id = uuid.uuid4().hex
        for change in changes:
            change.update(edit_version=candidate['edit_version'], batch_id=batch_id)
            candidate['history'].append(change)
            candidate['overrides'][str(change['source_id'])] = {
                'text': change['after'], 'source_sha256': change['source_sha256']}
    return candidate, changes


def atomic_state(path, state):
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
