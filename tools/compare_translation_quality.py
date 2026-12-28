"""Compare frozen synthetic runs offline, with every source row included."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pipeline.translation_quality import load_quality_pack, load_quality_outputs, compare_quality_outputs, verify_quality_manifest, validate_quality_run_pair


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pack',type=Path,required=True)
    parser.add_argument('--manifest',type=Path)
    parser.add_argument('--before',type=Path,required=True)
    parser.add_argument('--after',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    manifest_path=args.manifest or args.pack.parent/'manifest.json'
    manifest=verify_quality_manifest(manifest_path)
    if args.pack.resolve() != (manifest_path.parent/args.pack.name).resolve() or args.pack.name not in manifest['files_sha256']:
        raise ValueError('Pack must be listed in the frozen manifest')
    validate_quality_run_pair(json.loads(args.before.read_text(encoding='utf-8')),
        json.loads(args.after.read_text(encoding='utf-8')),manifest['files_sha256'][args.pack.name])
    report=compare_quality_outputs(load_quality_pack(args.pack),load_quality_outputs(args.before),load_quality_outputs(args.after))
    report['pack_version']=manifest.get('version')
    report['pack_sha256']=manifest['files_sha256'][args.pack.name]
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    lines=['# 脱敏翻译对照', '', '机器生成、未经过真人标注；数字检查只是复核线索，质量准确率为 null。', '',
        '| ID | 原文 | 基线 | 候选 | 数字/空行线索（基线 → 候选） | 候选风险 |',
        '| --- | --- | --- | --- | --- | --- |']
    def cell(value):
        return str(value).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('|','\\|').replace('\n','<br>')
    for row in report['rows']:
        flags=', '.join(row['baseline_flags'])+' → '+', '.join(row['candidate_flags'])
        lines.append('| '+' | '.join(cell(value) for value in (row['case_id'],row['source'],row['baseline'],row['candidate'],flags,', '.join(row['candidate_risk_reasons'])))+' |')
    args.output.with_suffix('.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    print(json.dumps(report['summary'],ensure_ascii=False))


if __name__=='__main__':
    main()
