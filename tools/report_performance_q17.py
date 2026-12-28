"""Render a local job record to a standalone Chinese diagnostic report."""
from pathlib import Path
import argparse
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from web.performance_trace_q17 import render_report
from web.workspace_paths import checked_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('job', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    job = json.loads(args.job.read_text(encoding='utf-8'))
    if not isinstance(job, dict):
        parser.error('任务记录必须是JSON对象')
    try:
        sidecar = checked_path(args.job.parent, 'segment-delivery/performance-timing.json')
        if sidecar.is_file() and sidecar.stat().st_size <= 2*1024**2:
            trace = json.loads(sidecar.read_text(encoding='utf-8'))
            if isinstance(trace, dict):
                job['performance_trace'] = trace
    except (OSError, ValueError, TypeError):
        pass
    with args.output.open('x', encoding='utf-8') as out:
        out.write(render_report(job))
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
    print('已生成任务耗时诊断')


if __name__ == '__main__':
    main()
