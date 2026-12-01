"""Offline, manifest-verified and no-clobber installer for an independent Wiki."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import sys
from datetime import datetime, timezone

for stream in (sys.stdout,sys.stderr):
    if hasattr(stream,'reconfigure'):
        stream.reconfigure(encoding='utf-8')

if sys.version_info < (3,11):
    raise SystemExit('Python 3.11 or later is required; check the interpreter path in INSTALL.md.')

ROOT = Path(__file__).resolve().parent
VERSION = '1.0.0'


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def no_links(path: Path) -> None:
    for part in [path, *path.parents]:
        if os.path.lexists(part):
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError(f'Symlink, junction or reparse point refused: {part}')


def relative(name: str) -> Path:
    value = PurePosixPath(name)
    if not name or value.is_absolute() or '..' in value.parts or '\\' in name or ':' in name or value.as_posix() != name:
        raise ValueError(f'Unsafe package path: {name}')
    return Path(*value.parts)


def inventory(root: Path) -> dict[str, str]:
    result = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in {'.git', '__pycache__', '.pytest_cache'})
        for name in dirs:
            no_links(Path(current) / name)
        for name in sorted(files):
            p = Path(current) / name
            rel = p.relative_to(root).as_posix()
            if rel == 'release-manifest.json' or name.endswith(('.pyc', '.pyo')):
                continue
            no_links(p)
            if not p.is_file():
                raise ValueError(f'Not a regular package file: {p}')
            result[rel] = sha(p.read_bytes())
    return result


def verify(root: Path = ROOT) -> dict:
    no_links(root)
    manifest = json.loads((root / 'release-manifest.json').read_text(encoding='utf-8'))
    if manifest.get('format') != 'obsidian-wiki-kit-release-v1' or manifest.get('version') != VERSION:
        raise ValueError('Unknown release manifest')
    expected = manifest['files']
    for name in expected:
        relative(name)
    actual = inventory(root)
    if actual != expected:
        raise ValueError('Package integrity mismatch: ' + ', '.join(sorted(k for k in actual.keys() | expected.keys() if actual.get(k) != expected.get(k))))
    return manifest


def _is_inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def make_plan(vault: Path, skills_root: Path, root: Path = ROOT) -> tuple[list[dict], dict]:
    manifest = verify(root)
    for p in [vault, skills_root]:
        if not p.is_absolute():
            raise ValueError('Installation paths must be absolute')
        no_links(p)
    vault, skills_root = vault.absolute(), skills_root.absolute()
    if _is_inside(vault, root) or _is_inside(root, vault):
        raise ValueError('Vault and package source must be disjoint')
    if _is_inside(skills_root, vault) or _is_inside(vault, skills_root) or _is_inside(skills_root, root):
        raise ValueError('Skills directory, vault and package must be separate')
    existing_skill=skills_root/'obsidian-wiki-kit'
    no_links(existing_skill)
    if existing_skill.exists() and any(p.name!='SKILL.md' for p in existing_skill.iterdir()):
        raise ValueError('Existing same-name custom skill directory preserved; choose a different skill root')
    rows = []
    for name in manifest['files']:
        if name.startswith('tooling/'):
            rows.append({'target':vault / '.wiki-kit/scripts' / relative(name[8:]),
                         'data':(root / relative(name)).read_bytes(), 'kind':'runtime'})
        elif name.startswith('vault-template/'):
            rows.append({'target':vault / relative(name[15:]),
                         'data':(root / relative(name)).read_bytes(), 'kind':'template'})
    config = {'format':'obsidian-wiki-kit-config-v1','version':VERSION,'vault_root':str(vault),
              'building_database':'excluded','automations_enabled':False}
    rows.append({'target':vault / '.wiki-kit/config.json',
                 'data':(json.dumps(config,ensure_ascii=False,indent=2)+'\n').encode(), 'kind':'runtime'})
    skill = (root / 'skill/SKILL.template.md').read_text(encoding='utf-8')
    substitutions = {'{{VAULT}}':str(vault),'{{PYTHON}}':str(Path(sys.executable).absolute()),
                     '{{TOOL}}':str(vault / '.wiki-kit/scripts/wiki_kit.py')}
    for before, after in substitutions.items():
        skill = skill.replace(before, after)
    rows.append({'target':skills_root / 'obsidian-wiki-kit/SKILL.md', 'data':skill.encode(), 'kind':'skill'})
    conflicts = []
    for row in rows:
        p = row['target']
        no_links(p)
        for parent in p.parents:
            if parent.exists() and not parent.is_dir():
                raise ValueError(f'Parent is not a directory: {parent}')
        if not p.exists():
            row['action'] = 'create'
        elif p.is_file() and p.read_bytes() == row['data']:
            row['action'] = 'identical'
        elif row['kind'] == 'template' and p.is_file():
            row['action'] = 'preserve-existing'
        else:
            row['action'] = 'conflict'
            conflicts.append(str(p))
    if conflicts:
        raise ValueError('Custom runtime/skill preserved; install blocked before writes: ' + ', '.join(conflicts))
    summary = {'package':'obsidian-wiki-kit','version':VERSION,'vault_root':str(vault),
               'skills_root':str(skills_root),'source_manifest_sha256':sha((root/'release-manifest.json').read_bytes()),
               'plan':[{'path':str(r['target']),'action':r['action'],'sha256':sha(r['data'])} for r in rows],
               'runtime_on_recipient':'NOT_TESTED','automation_enabled':False}
    return rows, summary


def install(vault: Path, skills_root: Path, *, apply: bool = False, root: Path = ROOT) -> dict:
    rows, summary = make_plan(vault, skills_root, root)
    if not apply:
        return {'mode':'plan',**summary}
    # A single installer holds both independently supplied target roots.
    locks, created = [], []
    lock_paths = [vault.parent / ('.'+vault.name+'.wiki-kit-install.lock'),
                  skills_root.parent / ('.'+skills_root.name+'.wiki-kit-install.lock')]
    nonce = os.urandom(24).hex().encode()
    try:
        for lock in sorted(set(lock_paths),key=lambda p:str(p).casefold()):
            no_links(lock)
            lock.parent.mkdir(parents=True,exist_ok=True)
            with lock.open('xb') as f:
                f.write(nonce)
            locks.append(lock)
        # Recompute after acquiring both locks; customized files remain untouched.
        rows, summary = make_plan(vault,skills_root,root)
        no_links(vault/'.wiki-kit/install-receipt.json')
        for row in rows:
            if row['action'] != 'create':
                continue
            p = row['target']
            no_links(p)
            p.parent.mkdir(parents=True,exist_ok=True)
            with p.open('xb') as f:
                created.append((p,sha(row['data'])))
                f.write(row['data'])
                f.flush()
                os.fsync(f.fileno())
            if sha(p.read_bytes()) != sha(row['data']):
                raise RuntimeError(f'Install readback failed: {p}')
        receipt = vault / '.wiki-kit/install-receipt.json'
        no_links(receipt)
        if not receipt.exists():
            data = (json.dumps({'created_at':datetime.now(timezone.utc).isoformat(),**summary},ensure_ascii=False,indent=2)+'\n').encode()
            with receipt.open('xb') as f:
                f.write(data)
            created.append((receipt,sha(data)))
        return {'mode':'applied','created_files':len(created),**summary}
    except Exception:
        for p,expected in reversed(created):
            no_links(p)
            if p.is_file() and sha(p.read_bytes()) == expected:
                p.unlink()
        raise
    finally:
        for lock in reversed(locks):
            if lock.is_file() and lock.read_bytes() == nonce:
                lock.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify',action='store_true')
    parser.add_argument('--vault',type=Path)
    parser.add_argument('--skills-root',type=Path,default=Path.home()/'.agents/skills')
    parser.add_argument('--apply',action='store_true')
    args = parser.parse_args()
    try:
        if args.verify:
            result = {'verified':True,'files':len(verify()['files']),'version':VERSION}
        else:
            if args.vault is None:
                parser.error('--vault is required for installation')
            result = install(args.vault.expanduser(),args.skills_root.expanduser(),apply=args.apply)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        print(f'BLOCKED: {exc}',file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
