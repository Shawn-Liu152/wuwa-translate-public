"""A valid full render does not depend on disposable intermediate segments."""
from pathlib import Path
import pytest

from tests.test_segment_delivery_oct09 import setup, run_final
from tests.test_assembly_reuse_q15 import track_joins
from web import segment_delivery as delivery


@pytest.mark.parametrize('damage', ['receipt', 'missing_receipt', 'output', 'missing_output'])
def test_valid_full_video_skips_damaged_intermediate_segment(setup, monkeypatch, damage):
    manager, workspace, video, subtitle, encodes = setup
    joins = track_joins(monkeypatch)
    first = run_final(manager, video, subtitle)
    record = next((workspace/'segment-delivery').glob('segment-0001-*.json'))
    intermediate = record.with_suffix('.mp4')
    if damage == 'receipt':
        record.write_text('{', encoding='utf-8')
    elif damage == 'missing_receipt':
        record.rename(record.with_suffix('.kept-json'))
    elif damage == 'output':
        intermediate.write_bytes(b'damaged intermediate')
    else:
        intermediate.rename(intermediate.with_suffix('.kept-mp4'))
    before = {p: p.read_bytes() for p in record.parent.glob('segment-0001-*') if p.is_file()}
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    manager._save(job)
    second = run_final(manager, video, subtitle)
    assert second['video_parts_current'] and second['burned_video_current']
    assert second['artifacts']['final.zh.burned.mp4'] == first['artifacts']['final.zh.burned.mp4']
    assert len(joins) == 1
    assert len(encodes) == 2, 'A verified full video must bypass intermediate re-encoding'
    assert all(p.read_bytes() == value for p, value in before.items())
    assert record.exists() == (damage != 'missing_receipt')
    assert intermediate.exists() == (damage != 'missing_output')


def test_repack_does_not_read_intermediate_media(setup, monkeypatch):
    manager, workspace, video, subtitle, encodes = setup
    first = run_final(manager, video, subtitle)
    intermediates = set((workspace/'segment-delivery').glob('segment-*.mp4'))
    assert len(intermediates) == 2
    opened = []
    actual = Path.open
    def observe(path, *args, **kwargs):
        if path in intermediates:
            opened.append(path)
        return actual(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', observe)
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    manager._save(job)
    second = run_final(manager, video, subtitle)
    assert second['video_parts_current']
    assert second['artifacts']['final.zh.burned.mp4'] == first['artifacts']['final.zh.burned.mp4']
    assert not opened, 'Repacking must not read encoded intermediates when the full render validates'
    assert len(encodes) == 2


def test_bad_full_video_still_repairs_damaged_segment(setup, monkeypatch):
    manager, workspace, video, subtitle, encodes = setup
    joins = track_joins(monkeypatch)
    first = run_final(manager, video, subtitle)
    original = Path(first['artifacts']['final.zh.burned.mp4'])
    original.write_bytes(b'damaged full video')
    record = next((workspace/'segment-delivery').glob('segment-0001-*.json'))
    record.write_text('{', encoding='utf-8')
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    manager._save(job)
    second = run_final(manager, video, subtitle)
    assert second['video_parts_current'] and second['burned_video_current']
    assert second['artifacts']['final.zh.burned.mp4'] != str(original)
    assert original.read_bytes() == b'damaged full video'
    assert len(encodes) == 3 and len(joins) == 2


def test_review_change_during_full_validation_blocks_publication(setup, monkeypatch):
    manager, workspace, video, subtitle, encodes = setup
    first = run_final(manager, video, subtitle)
    output = Path(first['artifacts']['final.zh.burned.mp4'])
    changed = [False]
    actual = delivery._file_sha
    def change_review(path):
        result = actual(path)
        if Path(path) == output:
            changed[0] = True
        return result
    monkeypatch.setattr(delivery, '_file_sha', change_review)
    monkeypatch.setattr(manager, 'risks', lambda *a: ([{
        'review_required': True, 'state': 'open'}] if changed[0] else []))
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    manager._save(job)
    second = run_final(manager, video, subtitle)
    assert changed[0] and not second['burned_video_current'] and not second['video_parts_current']
    assert len(encodes) == 2
    with pytest.raises(FileNotFoundError):
        manager.artifact_path('segment-case', 'final.zh.burned.mp4')
