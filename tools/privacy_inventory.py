"""Read-only migration inventory. Never open data contents or system credentials."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import stat


def _reparse(path: Path) -> bool:
    info=path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info,'st_file_attributes',0) & 0x400)


def _scope(relative: Path) -> str:
    name=relative.name.lower()
    if relative.as_posix() == 'data/translation_memory.json': return 'global_translation_memory'
    if relative.as_posix() == 'data/glossary.db': return 'term_store'
    if name == '.env' or 'cookie' in name: return 'credential_file'
    if any(part.lower() in {'history','snapshot','snapshots','.snapshots'} for part in relative.parts) or '.bak' in name: return 'task_snapshot'
    if relative.parts[0] == 'download': return 'task_workspace'
    return 'private_report'


def inventory(project: Path, *, max_files: int = 100_000) -> dict:
    project=Path(project).absolute()
    if _reparse(project) or not project.is_dir():
        raise ValueError('Project must be a normal directory')
    if max_files < 1: raise ValueError('max_files must be positive')
    files=[]
    skipped=[]
    truncated=False
    roots=[project/'download', project/'reports', project/'data/translation_memory.json',
           project/'data/glossary.db', project/'.env', project/'youtube_cookies.txt']
    pending=[path for path in roots if path.exists() or path.is_symlink()]
    while pending:
        path=pending.pop()
        relative=path.relative_to(project)
        try:
            if _reparse(path):
                skipped.append(relative.as_posix())
                continue
            info=path.lstat()
            if stat.S_ISDIR(info.st_mode):
                pending.extend(sorted(path.iterdir(), key=lambda value:value.name))
                continue
            if not stat.S_ISREG(info.st_mode): continue
            if len(files) >= max_files:
                truncated=True
                break
            files.append({'path':relative.as_posix(),'scope':_scope(relative),'bytes':info.st_size})
        except OSError:
            skipped.append(relative.as_posix())
    return {'schema':1,'read_only':True,'files':sorted(files,key=lambda row:row['path']),
            'total_files':len(files),'total_bytes':sum(row['bytes'] for row in files),
            'skipped_links_or_unreadable':sorted(skipped),'truncated':truncated,
            'not_inventoried':['Windows Credential Manager','private cookie directory outside project','external backups'],
            'retention':'Deleting a task retains global memory, other task snapshots, credentials and external backups.'}


def main() -> None:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project',type=Path,default=Path(__file__).resolve().parents[1])
    parser.add_argument('--max-files',type=int,default=100_000)
    args=parser.parse_args()
    print(json.dumps(inventory(args.project,max_files=args.max_files),ensure_ascii=False,indent=2))


if __name__ == '__main__': main()
