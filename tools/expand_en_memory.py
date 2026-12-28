"""Phase 6: expand EN approved few-shot (v3 — real field names).

round2 item: {key, round2_text, decision, ...}; risk item: {source_text,
translated, reasons, ...}. Pair by matching key's timestamp range with
risk items, or simply use risk source_text + keep round2_text by order
of appearance in final (keys align by cue order).
"""
import json
import sys
import uuid
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

TM_PATH = BASE / 'data' / 'translation_memory.json'
R2_PATH = BASE / 'download' / 'finalblind-oRkLMSh9F1Y' / 'final.zh.round2.results.json'
RISK_PATH = BASE / 'download' / 'finalblind-oRkLMSh9F1Y' / 'final.zh.risk.generated.json'

tm = json.loads(TM_PATH.read_text(encoding='utf-8'))
entries = tm['entries']
en_approved = [e for e in entries if e.get('source_language') == 'en' and e.get('approved')]
existing_src = {e.get('source', '').strip().lower() for e in en_approved}
print(f'en approved now: {len(en_approved)}')

r2 = json.loads(R2_PATH.read_text(encoding='utf-8'))
keeps = [i for i in r2['items'] if i.get('decision') == 'keep' and (i.get('round2_text') or '').strip()]

# risk items: source_text -> reasons (by cue order key prefix match)
risk_items = json.loads(RISK_PATH.read_text(encoding='utf-8')).get('items', [])
BLOCK = {'negation_missing', 'condition_marker_missing', 'incomplete_fragment',
         'empty_translation', 'text_conflict', 'source_unresolved'}

# Build source lookup: risk key format is likely 'arbitration:ts|ts|n' or similar;
# round2 key is 'entity_guard:ts|ts|n'. Strip prefix, match on 'ts|ts|n' tail.
src_by_tail = {}
for item in risk_items:
    src = (item.get('source_text') or '').strip()
    if not src:
        continue
    k = str(item.get('key') or item.get('id') or '')
    tail = k.split(':', 1)[-1] if ':' in k else k
    src_by_tail[tail] = (src, item.get('reasons', []))

candidates = []
for it in keeps:
    k = str(it.get('key', ''))
    tail = k.split(':', 1)[-1] if ':' in k else k
    src, reasons = src_by_tail.get(tail, ('', []))
    tgt = (it.get('round2_text') or '').strip()
    if not src or not tgt:
        continue
    if src.lower() in existing_src:
        continue
    if len(src.split()) < 4:
        continue
    if any(r.split(':')[0] in BLOCK for r in reasons):
        continue
    candidates.append({'source_text': src, 'translated': tgt, 'reasons': reasons[:2]})

print(f'keep(with text)={len(keeps)} eligible after filters={len(candidates)}')
for c in candidates[:15]:
    print(f'  [{c["reasons"]}] {c["source_text"][:50]} -> {c["translated"][:35]}')

if '--apply' in sys.argv:
    added = 0
    for c in candidates:
        if added >= 30:
            break
        entries.append({
            'id': f'fb-{uuid.uuid4().hex[:10]}',
            'source': c['source_text'],
            'source_normalized': c['source_text'].lower(),
            'previous': None,
            'final': c['translated'],
            'game': 'wuwa',
            'source_language': 'en',
            'target_language': 'zh-CN',
            'error_type': None,
            'approved': True,
            'seen_count': 1,
            'created_at': '2026-08-11',
            'updated_at': '2026-08-11',
            'last_job_id': 'finalblind-oRkLMSh9F1Y',
            'last_risk_key': None,
        })
        added += 1
    TM_PATH.write_text(json.dumps(tm, ensure_ascii=False, indent=1), encoding='utf-8')
    en_after = len([e for e in entries if e.get('source_language') == 'en' and e.get('approved')])
    print(f'[applied] +{added} en approved (en approved now {en_after})')
else:
    print('[dry-run] pass --apply to write')
