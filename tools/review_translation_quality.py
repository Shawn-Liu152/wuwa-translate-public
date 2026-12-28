"""Compute quality only from a complete, user-reviewed offline packet."""
import argparse
import csv
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pipeline.quality_human_review import human_metrics

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--labels', required=True)
    parser.add_argument('--previous-labels', help='Optional previously completed primary labels; matching observations are not re-reviewed')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    manifest = json.loads(Path(args.manifest).read_text(encoding='utf-8'))
    with Path(args.labels).open(encoding='utf-8-sig', newline='') as stream:
        labels = list(csv.DictReader(stream))
    if args.previous_labels:
        with Path(args.previous_labels).open(encoding='utf-8-sig',newline='') as stream:
            labels += list(csv.DictReader(stream))
    result = human_metrics(manifest, labels)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print('Validated genuine human review and wrote metrics')

if __name__ == '__main__':
    main()
