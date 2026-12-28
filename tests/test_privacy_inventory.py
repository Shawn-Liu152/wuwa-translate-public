import json
from pathlib import Path
import pytest

from tools.privacy_inventory import inventory


def test_inventory_identifies_retained_scopes_without_reading_contents(tmp_path, monkeypatch):
    for name in ('data/translation_memory.json','data/glossary.db',
                 'download/job-one/history/final.zh.srt','download/job-two/final.zh.srt',
                 '.env','reports/private-review.json'):
        path=tmp_path/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(b'SECRET_CONTENT_MUST_NOT_BE_READ')
    monkeypatch.setattr(Path,'read_bytes',lambda *_: pytest.fail('Inventory must only stat'))
    monkeypatch.setattr(Path,'read_text',lambda *_a,**_k: pytest.fail('Inventory must only stat'))
    report=inventory(tmp_path)
    assert report['read_only'] is True
    assert {'global_translation_memory','term_store','task_snapshot','task_workspace','credential_file','private_report'} <= {row['scope'] for row in report['files']}
    serialized=json.dumps(report)
    assert 'SECRET_CONTENT' not in serialized and str(tmp_path) not in serialized
    assert report['total_files'] == 6


def test_inventory_stops_at_limit_and_never_deletes(tmp_path):
    data=tmp_path/'download/job-one'
    data.mkdir(parents=True)
    for index in range(5): (data/f'{index}.srt').write_bytes(b'fixture')
    report=inventory(tmp_path,max_files=2)
    assert report['truncated'] is True and report['total_files']==2
    assert len(list(data.iterdir())) == 5


from tests.test_runtime_boundaries import link_directory


def test_inventory_skips_workspace_junction_without_visiting_target(tmp_path, link_directory):
    project=tmp_path/'project'
    outside=tmp_path/'outside'
    (project/'download').mkdir(parents=True)
    outside.mkdir()
    (outside/'external-secret.srt').write_bytes(b'outside fixture')
    link_directory(project/'download/linked',outside)
    report=inventory(project)
    assert report['files'] == []
    assert report['skipped_links_or_unreadable'] == ['download/linked']
