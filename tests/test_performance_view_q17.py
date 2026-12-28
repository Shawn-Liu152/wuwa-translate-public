"""Exercise the actual small renderer with escaped and unknown diagnostics."""
from pathlib import Path
import shutil
import subprocess
import sys
import json
import pytest


def test_chinese_performance_table_escapes_labels_and_keeps_unknown_times():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    script = (Path(__file__).resolve().parents[1]/'web/static/app.js').read_text(encoding='utf-8')
    start = script.index('function renderPerformanceBreakdown(')
    function = script[start:script.index('function renderBurnedVideoExport(', start)]
    harness = """
const assert = require('node:assert/strict');
function escapeHtml(s) {return String(s).replaceAll('<','&lt;').replaceAll('>','&gt;');}
const value = {performance_breakdown:{recorded_count:1, stages:{
  encode:{label:'<unsafe>',active_seconds:3.125,failed_count:0,unfinished_count:1},
  split:{label:'分P',active_seconds:null,failed_count:0,unfinished_count:0}
}}};
const html = renderPerformanceBreakdown(value);
assert.ok(html.includes('&lt;unsafe&gt;') && !html.includes('<unsafe>'));
assert.ok(html.includes('3.13 秒') && html.includes('未记录'));
assert.ok(html.includes('未结束 1') && html.includes('不可相加'));
assert.equal(renderPerformanceBreakdown({}), '');
value.performance_breakdown.truncated = true;
assert.ok(renderPerformanceBreakdown(value).includes('记录不完整'));
"""
    subprocess.run([node, '-e', function+harness], capture_output=True, check=True, text=True)


def test_standalone_report_reads_sidecar_for_relative_job_path(tmp_path):
    root = Path(__file__).resolve().parents[1]
    job = tmp_path/'sample'/'job.json'
    job.parent.mkdir()
    original = json.dumps({'id':'sample','generation':1,'options':{}})
    job.write_text(original, encoding='utf-8')
    sidecar = job.parent/'segment-delivery'/'performance-timing.json'
    sidecar.parent.mkdir()
    sidecar.write_text(json.dumps({'schema_version':1,'events':[{
        'stage':'encode','generation':1,'clock_id':'a'*32,'state':'finished',
        'mono_start':0.,'mono_end':3.}]}), encoding='utf-8')
    subprocess.run([sys.executable, '-I', str(root/'tools/report_performance_q17.py'),
        'sample/job.json', 'report.html'], cwd=tmp_path, capture_output=True, check=True)
    assert '3.000 秒' in (tmp_path/'report.html').read_text(encoding='utf-8')
    assert job.read_text(encoding='utf-8') == original
