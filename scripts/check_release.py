"""Scan the whole text payload or the exact Git staged blobs; do not print matches."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import install

PATTERNS=[re.compile(x) for x in [r'\bsk-[A-Za-z0-9_-]{24,}',r'\bgh[pousr]_[A-Za-z0-9]{24,}',
    r'\bAKIA[A-Z0-9]{16}\b',r'\bAIza[A-Za-z0-9_-]{30,}',r'-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----',
    r'(?im)^\s*(?:api_key|access_token|refresh_token|client_secret)\s*[=:]\s*["\x27]?[A-Za-z0-9_./+-]{16,}']]


def check(root:Path,forbidden:list[str],staged:bool=False)->dict:
    findings=[]
    if staged:
        names=subprocess.check_output(['git','-C',str(root),'diff','--cached','--name-only','--diff-filter=ACMR','-z']).decode().split('\0')
        blobs={n:subprocess.check_output(['git','-C',str(root),'show',':'+n]) for n in names if n}
    else:
        install.verify(root)
        blobs={n:(root/install.relative(n)).read_bytes() for n in install.inventory(root)}
        blobs['release-manifest.json']=(root/'release-manifest.json').read_bytes()
    for name,data in blobs.items():
        if len(data)>10*1024*1024 or re.search(r'(?i)(\.db|\.sqlite\w*|-wal|-shm|-journal|\.zip|\.pem|\.key)$',name):
            findings.append({'path':name,'kind':'forbidden-type'});continue
        try:text=data.decode('utf-8-sig')
        except UnicodeDecodeError:
            findings.append({'path':name,'kind':'unscannable'});continue
        for pattern in PATTERNS:
            if pattern.search(text):findings.append({'path':name,'kind':'credential-pattern'})
        if re.search(r'(?i)[A-Z]:[\\/](?:Users|Obsidian|AI|Codex)|/(?:Users)/[A-Za-z0-9_.-]+/',text):
            findings.append({'path':name,'kind':'source-machine-path'})
        if any(v.casefold() in text.casefold() for v in forbidden):
            findings.append({'path':name,'kind':'source-owner-identifier'})
    return {'passed':not findings,'files_scanned':len(blobs),'scope':'staged-blobs' if staged else 'release-text-tree','findings':findings}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--root',type=Path,default=ROOT)
    p.add_argument('--forbid',action='append',required=True);p.add_argument('--staged',action='store_true')
    a=p.parse_args();r=check(a.root,a.forbid,a.staged);print(json.dumps(r,ensure_ascii=False,indent=2));raise SystemExit(0 if r['passed'] else 1)
