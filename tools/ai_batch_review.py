"""Offline CLI for Codex subtitle review; never submits or contacts a model."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.ai_batch_review_core import build_pack, collect_reviews, prepare_payload


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('pack', 'collect', 'prepare'):
        command = sub.add_parser(name)
        command.add_argument('--view', required=True, type=Path,
                             help='saved current GET subtitles JSON; no live task is read')
        command.add_argument('--job-id', required=True, help='explicit intended job ID on every command')
        command.add_argument('--output', required=True, type=Path, help='new file; existing file is never overwritten')
        if name == 'pack':
            command.add_argument('--batch-size', type=int, default=25)
            command.add_argument('--context', type=int, default=2)
            command.add_argument('--max-chars', type=int, default=16000)
        else:
            command.add_argument('--pack', required=True, type=Path)
            command.add_argument('--reviews', required=True, type=Path,
                                 help='JSON array with one bound response per packet')
        if name == 'prepare':
            command.add_argument('--approvals', required=True, type=Path)
            command.add_argument('--approve-ai-edits', action='store_true',
                                 help='Codex has actually checked the independent review and approves exporting edits')
    args = parser.parse_args(argv)
    read = lambda p: json.loads(p.read_text(encoding='utf-8-sig'))
    try:
        view = read(args.view)
        if args.command == 'pack':
            result = build_pack(view, args.job_id, batch_size=args.batch_size,
                                context=args.context, max_chars=args.max_chars)
        else:
            pack, reviews = read(args.pack), read(args.reviews)
            if args.command == 'collect':
                result = collect_reviews(view, pack, reviews, job_id=args.job_id)
            else:
                result = prepare_payload(view, pack, reviews, read(args.approvals),
                                         job_id=args.job_id, authorize=args.approve_ai_edits)
        # All validation precedes exclusive creation. No source/output clobber.
        with args.output.open('x', encoding='utf-8') as out:
            json.dump(result, out, ensure_ascii=False, indent=2)
            out.write('\n')
    except (ValueError, OSError, TypeError) as error:
        print(f'Review preparation refused: {error}', file=sys.stderr)
        return 2
    print(json.dumps({'command': args.command, 'output': str(args.output),
                      'automatic_submission': False}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
