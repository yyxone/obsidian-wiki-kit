"""Offline Wiki operations; all compiled-page writes use the inherited writer."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

for stream in (sys.stdout,sys.stderr):
    if hasattr(stream,'reconfigure'):
        stream.reconfigure(encoding='utf-8')


def strict_path(vault: Path, name: str) -> Path:
    if not isinstance(name,str) or not name or '/' in name or '\\' in name or ':' in name or not name.endswith('.md') or name in {'.md','..md'}:
        raise ValueError('Target must be one flat Markdown filename')
    p = vault / 'wiki' / name
    for part in [p,*p.parents]:
        if part.is_symlink() or (part.exists() and getattr(part.lstat(),'st_file_attributes',0) & 0x400):
            raise ValueError('Symlink/junction refused')
    if p.resolve(strict=False).parent != (vault/'wiki').resolve(strict=True):
        raise ValueError('Target outside wiki')
    return p


def apply_plan(plan_file: Path, vault: Path) -> dict:
    from wiki_write_integrity import WikiWriteRequest,gated_atomic_batch_replace
    plan = json.loads(plan_file.read_text(encoding='utf-8'))
    if plan.get('format') != 'wiki-kit-write-plan-v1' or not isinstance(plan.get('pages'),list):
        raise ValueError('Invalid write plan')
    names = [r['target'] for r in plan['pages']]
    if len(names) != len(set(names)) or 'log.md' not in names:
        raise ValueError('Unique targets and a complete log.md candidate are required')
    if not {'index-work.md','index-life.md'}.intersection(names):
        raise ValueError('A complete work/life index candidate is required')
    requests = []
    for row in plan['pages']:
        if 'expected_base_sha256' not in row:
            raise ValueError('Every target requires its generation-time base SHA, including explicit null for absent files')
        candidate = Path(row['candidate_file'])
        if not candidate.is_absolute() or candidate.is_symlink() or not candidate.is_file():
            raise ValueError('Candidate must be an existing absolute regular file')
        approval = Path(row['review_approval_file']) if row.get('review_approval_file') else None
        requests.append(WikiWriteRequest(target=strict_path(vault,row['target']),
            candidate_bytes=candidate.read_bytes(),expected_base_sha256=row['expected_base_sha256'],
            review_approval_file=approval))
    receipts = gated_atomic_batch_replace(requests,vault_root=vault,
        gate_path=Path(__file__).parent/'wiki_write_gate.py')
    return {'status':'written','receipts':[r.__dict__ for r in receipts],
            'source_files_moved':False}


def search(vault: Path, query: str) -> list[dict]:
    terms = query.casefold().split()
    if not terms:
        raise ValueError('Search query must not be empty')
    results = []
    for p in sorted((vault/'wiki').glob('*.md')):
        strict_path(vault,p.name)
        data=p.read_text(encoding='utf-8')
        lowered=data.casefold()
        score=sum(lowered.count(t)+5*p.stem.casefold().count(t) for t in terms)
        if score:
            lines=[{'line':i,'text':l[:260]} for i,l in enumerate(data.splitlines(),1) if any(t in l.casefold() for t in terms)]
            results.append({'path':str(p),'score':score,'matches':lines[:6]})
    return sorted(results,key=lambda r:(-r['score'],r['path']))[:20]


def main() -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vault',type=Path)
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('doctor')
    p=sub.add_parser('search');p.add_argument('query')
    p=sub.add_parser('snapshot');p.add_argument('page')
    p=sub.add_parser('apply');p.add_argument('--plan',type=Path,required=True)
    p=sub.add_parser('client-check');p.add_argument('page')
    sub.add_parser('lint')
    args=parser.parse_args()
    if args.vault:
        os.environ['WIKI_VAULT_ROOT']=str(args.vault.expanduser().absolute())
    try:
        from runtime_paths import vault_root
        vault=vault_root()
        if args.command=='doctor':
            import yaml
            from wiki_write_integrity import _validate_target
            _validate_target(vault/'wiki/T-Example.md',vault)
            result={'status':'ready','python':sys.version.split()[0],'yaml':yaml.__version__,
                    'vault':str(vault),'pages':len(list((vault/'wiki').glob('*.md'))),
                    'building_database':'configured' if os.environ.get('WIKI_BUILDINGS_DB') else 'excluded',
                    'automation_enabled':False,'source_archiving':'manual after successful receipts'}
        elif args.command=='search':
            result=search(vault,args.query)
        elif args.command=='snapshot':
            p=strict_path(vault,args.page)
            data=p.read_bytes() if p.exists() else None
            result={'target':p.name,'expected_base_sha256':hashlib.sha256(data).hexdigest() if data is not None else None,
                    'content':data.decode('utf-8') if data is not None else None}
        elif args.command=='apply':
            result=apply_plan(args.plan,vault)
        else:
            name='wiki_client_verify.py' if args.command=='client-check' else 'wiki_lint.py'
            extra=[str(strict_path(vault,args.page)),'--json'] if args.command=='client-check' else ['--dry-run']
            return subprocess.call([sys.executable,'-B',str(Path(__file__).parent/name),*extra])
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    except Exception as exc:
        # Preserve the inherited writer's distinct committed/unknown outcomes.
        if type(exc).__name__=='WikiWriteCommittedCleanupError':
            print('WRITTEN_CLEANUP_FAILED: '+str(exc),file=sys.stderr);return 5
        if type(exc).__name__=='WikiWriteRollbackError':
            print('WRITE_STATE_UNKNOWN: '+str(exc),file=sys.stderr);return 6
        print('BLOCKED: '+str(exc),file=sys.stderr)
        return 2


if __name__=='__main__':
    raise SystemExit(main())
