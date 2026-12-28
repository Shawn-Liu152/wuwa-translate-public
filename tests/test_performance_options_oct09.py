import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from web.performance_options import PERFORMANCE_DEFAULTS, normalize_performance_options
from web.user_settings import UserSettingsStore
from web.workspace_config import resolve_task_root
from web.delivery_timing import summarize_delivery, permission_binding, observe_download_permission


@pytest.mark.parametrize('field,value', [
    ('translation_parallelism', 9), ('translation_parallelism', True),
    ('fragment_concurrency', 9), ('segment_pipeline', 1), ('segment_seconds', 299),
    ('max_part_gb', float('nan')), ('max_part_gb', 0), ('burn_profile', 'unknown'),
    ('hardware_decode', 'false'),
])
def test_invalid_controls_rejected_and_old_jobs_default(field, value):
    with pytest.raises(ValueError):
        normalize_performance_options({field: value}, strict=True)
    assert normalize_performance_options({field: value}) == PERFORMANCE_DEFAULTS


def test_storage_settings_are_nonsecret_and_read_without_credentials(tmp_path):
    class ForbiddenCredentials:
        def read(self):
            raise AssertionError('startup preferences must not access credentials')
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'version': 1, 'task_root': str(tmp_path / 'tasks'),
                               'task_disk_limit_gb': 128, 'segment_pipeline': True}), encoding='utf-8')
    store = UserSettingsStore(path, credential_store=ForbiddenCredentials())
    assert store.read_task_root() == str(tmp_path / 'tasks')
    assert store.read_task_disk_limit_gb() == 128


def test_root_validation_has_no_filesystem_mutation(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    tasks = tmp_path / 'dedicated' / 'tasks'
    assert resolve_task_root(project, tasks, validate_only=True) == tasks
    assert not tasks.exists()
    with pytest.raises(ValueError):
        resolve_task_root(project, tmp_path.anchor, validate_only=True)
    occupied = tmp_path / 'occupied'
    occupied.mkdir()
    (occupied / 'user.txt').write_text('preserve', encoding='utf-8')
    with pytest.raises(ValueError):
        resolve_task_root(project, occupied, validate_only=True)
    assert (occupied / 'user.txt').read_text() == 'preserve'


def test_segment_delivery_requires_every_current_requested_part():
    job = {'options': {'segment_pipeline': True}, 'video_parts_current': True,
           'delivery_timing': {'schema_version': 1, 'submitted_at': '2026-10-09T00:00:00'},
           'artifacts': {'part001.mp4': 'part001.mp4'}, 'exports': {
               'burned_video': {'status': 'completed', 'completed_at': '2026-10-09T00:01:00'},
               'video_parts': {'status': 'completed', 'parts': [{'artifact': 'part001.mp4'}]}}}
    kwargs = dict(video_current=True, review_ready=True, observed_at='2026-10-09T00:02:00')
    assert summarize_delivery(job, **kwargs)['end_to_end_seconds'] is None
    job['exports']['burned_video']['input_fingerprint'] = 'synthetic-current'
    binding = {**permission_binding(job), 'output_files': [
        {'artifact': 'final.zh.burned.mp4', 'path': 'full.mp4', 'file_signature': [10,20,30]},
        {'artifact': 'part001.mp4', 'path': 'part001.mp4', 'file_signature': [1,2,3]}]}
    for name in ('final.zh.burned.mp4', 'part001.mp4'):
        observe_download_permission(job, name, '2026-10-09T00:01:00', current_binding=binding)
    kwargs['current_binding'] = binding
    assert summarize_delivery(job, **kwargs)['end_to_end_seconds'] == 60
    stale = copy.deepcopy(job)
    stale['video_parts_current'] = False
    assert not summarize_delivery(stale, **kwargs)['video_ready']
    missing = copy.deepcopy(job)
    missing['exports']['video_parts']['parts'].append({'artifact': 'missing.mp4'})
    assert summarize_delivery(missing, **kwargs)['end_to_end_seconds'] is None


def test_part_downloads_hide_stale_and_incomplete_entries_and_escape_labels():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    script = (Path(__file__).resolve().parents[1] / 'web/static/app.js').read_text(encoding='utf-8')
    function = script[script.index('function renderSegmentProgress('):script.index('function renderDeliveryFiles(')]
    harness = """
const assert = require('node:assert/strict');
function escapeHtml(value) { return String(value).replaceAll('<', '&lt;').replaceAll('>', '&gt;'); }
const job = {id: 'safe', artifacts: {'ready.mp4': 'ready.mp4'}, exports: {video_parts: {parts: [
  {artifact: 'ready.mp4', filename: '<unsafe>', status: 'completed'},
  {artifact: 'missing.mp4', status: 'completed'},
  {artifact: 'ready.mp4', status: 'running', filename: 'incomplete'},
]}}};
const html = renderVideoParts(job);
assert.ok(html.includes('&lt;unsafe&gt;'));
assert.ok(!html.includes('missing.mp4'));
assert.ok(!html.includes('incomplete'));
job.status = 'running';
job.exports.processing_segments = {items: [{index: 1, review_required: true, progress: 15}]};
assert.ok(renderBurnedVideoExport(job, true).includes('等待审校'));
assert.ok(renderBurnedVideoExport(job, true).includes('第 1 段'));
assert.ok(renderBurnedVideoExport(job, true).includes('ready.mp4'));
job.exports.video_parts.current = false;
assert.equal(renderVideoParts(job), '');
"""
    subprocess.run([node, '-e', function + harness], check=True, capture_output=True, text=True)
