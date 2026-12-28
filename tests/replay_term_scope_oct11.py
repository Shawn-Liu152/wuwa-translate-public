"""Read-only prompt replay. Never calls a model or writes task/data files."""
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

root, evidence, output = map(Path, sys.argv[1:4])
sys.path.insert(0, str(root))
from pipeline.parser.srt_parser import Subtitle
from pipeline.translate.prompt_builder import load_prompt_builder
from pipeline.translate.term_senses import scoped_term_hints

blob = evidence.read_bytes()
rows = json.loads(blob)['rows']
with sqlite3.connect((root / 'data/glossary.db').as_uri() + '?mode=ro', uri=True) as db:
    terms = dict(db.execute('SELECT source_term,target_term FROM glossary WHERE source_language=?', ('en',)))
builder = load_prompt_builder(str(root / 'data'))
records = []
layouts = ['legacy-global-v1', 'source-local-v1']
if root.name == 'terms':
    layouts.append('source-local-v2')
for row in rows:
    cue = Subtitle(row['id'], row['start'], row['end'], row['source'])
    hashes = {}
    for layout in layouts:
        builder.term_scope_layout = layout
        prompt = builder.build([cue], full_glossary=terms)
        hashes[layout] = hashlib.sha256(prompt.encode()).hexdigest()
    old = scoped_term_hints(row['source'], terms, scope_layout='source-local-v1') if root.name == 'terms' else scoped_term_hints(row['source'], terms)
    new = scoped_term_hints(row['source'], terms)
    changed = {term: {'before': old.get(term), 'after': new.get(term)}
               for term in set(old) | set(new) if old.get(term) != new.get(term)}
    records.append({'id': row['id'], 'source': row['source'], 'prompt_sha256': hashes,
                    'binding_changes': changed})
result = {'source_sha256': hashlib.sha256(blob).hexdigest(), 'rows': len(records),
          'model_requests': 0, 'human_gold': False, 'new_quality_score': None,
          'purpose': 'observed historical prompt and binding replay only', 'records': records}
output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps({'rows':len(records), 'binding_changes':sum(bool(r['binding_changes']) for r in records), 'model_requests':0}))
