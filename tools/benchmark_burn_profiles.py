"""Bounded real-media benchmark. All generated videos together cover <=45 seconds."""
import argparse
import json
import subprocess
import time
from pathlib import Path

from pipeline.media_segments import ProcessingSegment, extract_segment_srt, concat_segments, split_by_size, _probe
from pipeline.parser.srt_parser import parse_srt, timestamp_to_ms
from pipeline.subtitle_burner import BurnRequest, MediaTrim, burn_subtitles


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--subtitles', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source-offset', type=float, default=2100)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError('Benchmark output must be new')
    args.output.mkdir(parents=True)
    cues = parse_srt(str(args.subtitles))
    report = {'scope': 'media_only', 'speed_target_verified': False,
              'rendered_seconds': 30, 'maximum_generated_video_seconds': 42, 'rows': []}

    def save():
        used = sum(p.stat().st_size for p in args.output.rglob('*') if p.is_file())
        report['output_bytes'] = used
        if used >= 800_000_000:
            raise RuntimeError('Media benchmark disk budget exceeded')
        (args.output / 'benchmark.json').write_text(json.dumps(report, indent=2), encoding='utf-8')

    for name, profile, decode, start, seconds in [
            ('balanced', 'balanced', False, 0, 6), ('balanced_warm', 'balanced', False, 0, 6),
            ('fast', 'fast', False, 0, 6),
            ('balanced_cuda', 'balanced', True, 0, 6),
            ('segment_first', 'fast', False, 0, 3), ('segment_second', 'fast', False, 3, 3)]:
        selected = tuple(s.id for s in cues if timestamp_to_ms(s.start) < (start + seconds)*1000
                         and timestamp_to_ms(s.end) > start*1000)
        segment = ProcessingSegment(1, start, start + seconds, selected)
        srt = args.output / f'{name}.srt'
        extract_segment_srt(cues, segment, srt)
        output = args.output / f'{name}.mp4'
        began = time.monotonic()
        try:
            result = burn_subtitles(BurnRequest(args.source, srt, output,
                trim=MediaTrim(args.source_offset + start, seconds), profile=profile,
                hardware_decode=decode, concat_safe=True))
            row = {'name': name, 'elapsed_seconds': time.monotonic()-began,
                   'encoder': result.encoder, 'bytes': output.stat().st_size, 'probe': _probe(output),
                   'diagnostic': json.loads(result.diagnostic_path.read_text(encoding='utf-8'))}
            # Three actual frames are kept for visual inspection, without more video outputs.
            row['frames'] = []
            for label, stamp in [('head', .4), ('middle', 2.8), ('tail', seconds-.2)]:
                frame = args.output / f'{name}-{label}.jpg'
                subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-n', '-ss', str(max(0, stamp)),
                    '-i', str(output), '-frames:v', '1', '-q:v', '2', str(frame)], check=True, timeout=30)
                row['frames'].append(str(frame))
        except Exception as error:
            row = {'name': name, 'error': str(error), 'elapsed_seconds': time.monotonic()-began}
        report['rows'].append(row)
        save()
    try:
        report['concat'] = concat_segments([args.output/'segment_first.mp4', args.output/'segment_second.mp4'], args.output/'concat.mp4')
    except Exception as error:
        report['concat_error'] = str(error)
    save()
    try:
        source = args.output/'balanced.mp4'
        report['split'] = split_by_size(source, args.output/'split', max_bytes=int(source.stat().st_size*.7))
    except Exception as error:
        report['split_error'] = str(error)
    save()
    print(json.dumps({k: v for k, v in report.items() if k != 'rows'}))
    print(json.dumps([{k: v for k, v in row.items() if k not in {'probe', 'diagnostic', 'frames'}} for row in report['rows']]))


if __name__ == '__main__':
    main()
